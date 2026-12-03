"""Witnesses for root-aware lifecycle status."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import socket
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from relay_engine import api_client, api_compose, api_definitions as d, api_platform, api_protocol
from relay_engine import api_registry, api_schema, api_wire, errors, jcs
from relay_engine import lifecycle_paths, lifecycle_state as state, store_backup, store_cli, store_layout, version


def _build_platform_with_test_held_arm():
    # Temporary H0 catalogue extension, only for the verified socket scenario.
    # Remove this helper and rerun that scenario unpatched when H0 lands.
    kind = 'held_identity_unavailable'
    kind_type = d.TypeRef('ApiUnavailableCauseHeldIdentityUnavailableKind')
    leaf = d.TypeRef('ApiUnavailableCauseHeldIdentityUnavailable')
    catalog = errors.api_error_catalog()
    opaque = next(node for node in d.discovery_definitions().types if node.name == 'OpaqueId')
    variants = tuple(
        replace(variant, branches=(*variant.branches, d.ErrorBranchDef(kind, 'inspect_held_store')))
        if variant.code == 'E_API_UNAVAILABLE' else variant for variant in catalog.variants
    )
    types = tuple(
        replace(node, shape=replace(node.shape, arms=(*node.shape.arms, leaf)))
        if node.name == 'ApiUnavailableCause' else node for node in catalog.types
    )
    catalog = replace(catalog, variants=variants, types=(*types, opaque,
        d.TypeDef(kind_type.name, d.LiteralSet((kind,))),
        d.TypeDef(leaf.name, d.Record((
            d.FieldDef('kind', kind_type),
            d.FieldDef('runtime_instance_id', d.TypeRef('OpaqueId')),
            d.FieldDef('build_id', d.TypeRef('Digest')),
            d.FieldDef('schema_digest', d.TypeRef('Digest')),
        ))),
    ))
    with patch.object(errors, 'api_error_catalog', return_value=catalog):
        return api_platform.build_platform()


class EngineStateTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.ready_path = str(Path(self.root) / 'ready.json')
        self.ready = api_client.ReadyFile(self.ready_path, str(Path(self.root) / 'api.sock'),
                                          'a' * 32, 'b' * 64, 'c' * 64, 4242)

    def test_not_answering_pid_pairs_with_ready_path(self):
        for pid, path in ((4242, None), (None, self.ready_path)):
            with self.subTest(pid=pid, path=path), self.assertRaises(ValueError):
                state.EngineState('not answering', None, pid, None, (), None, None, (), (),
                                  (), None, 'normal', path, None, state.RestoreNotChecked())

    def test_held_probe_unavailable_is_not_answering_without_pid(self):
        for kind in ('invalid_unavailable', 'timed_out'):
            with self.subTest(kind=kind), contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(state, '_probe_held_diagnostic',
                                                return_value=state.HeldProbeOutcome(kind)))
                identity = stack.enter_context(patch.object(store_layout, 'read_store_id'))
                normal_probe = stack.enter_context(patch.object(api_client, 'read_ready_file'))
                result = state.engine_state(self.root, probe=self.fail, lock=self.fail,
                                            clock=time.monotonic)
                self.assertEqual(result.state, 'not answering')
                self.assertIsNone(result.pid)
                self.assertIsNone(result.normal_ready_path)
                self.assertIsNone(result.build_id)
                self.assertIsNone(result.down_reason)
                self.assertEqual(result.restore_observation, state.RestoreNotChecked())
                self.assertEqual(state.state_json(result), {
                    'state': 'not_answering', 'pid': None, 'held_causes': [],
                    'stopped_at': None, 'stopped_by': None, 'holder': None, 'projects': [],
                })
                identity.assert_not_called()
                normal_probe.assert_not_called()

    def ready_observation(self, probe_result):
        def probe(ready, *, deadline):
            self.assertIs(ready, self.ready)
            self.assertGreater(deadline, time.monotonic())
            return probe_result

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(state, '_probe_held_diagnostic',
                                            return_value=state.HeldProbeOutcome('absent')))
            identity = stack.enter_context(patch.object(store_layout, 'read_store_id',
                                                       return_value=self.ready.store_id))
            stack.enter_context(patch.object(lifecycle_paths, 'ready_file_path',
                                            return_value=self.ready_path))
            stack.enter_context(patch.object(api_client, 'read_ready_file', return_value=self.ready))
            result = state.engine_state(self.root, probe=probe, lock=self.fail, clock=time.monotonic)
            identity.assert_called_once_with(os.path.realpath(self.root))
            return result

    def test_ready_timeout_preserves_decimal_pid_and_path(self):
        result = self.ready_observation(state.ProbeResult('timeout', None, None))
        self.assertEqual(result.state, 'not answering')
        self.assertEqual(result.pid, 4242)
        self.assertEqual(result.normal_ready_path, self.ready_path)
        self.assertEqual(result.restore_observation, state.RestoreNotChecked())
        self.assertEqual(state.state_json(result)['pid'], '4242')

    def test_ready_refusal_is_down_without_a_restore_check(self):
        result = self.ready_observation(state.ProbeResult('refused', None, None))
        self.assertEqual(result.state, 'down')
        self.assertEqual(result.normal_ready_path, self.ready_path)
        self.assertEqual(result.restore_observation, state.RestoreNotChecked())
        self.assertNotEqual(result.down_reason, 'ordinary')

    def running(self):
        return self.ready_observation(state.ProbeResult('answered', {
            'state': 'running', 'pid': '4242', 'held_causes': [], 'stopped_at': None,
            'stopped_by': None, 'holder': None, 'projects': [],
        }, 'd' * 64))

    def test_running_build_id_is_the_answering_process(self):
        result = self.running()
        self.assertEqual(result.state, 'running')
        self.assertEqual(result.build_id, 'd' * 64)
        self.assertNotEqual(result.build_id, self.ready.build_id)

    def test_ordinary_workers_empty_before_supervision(self):
        self.assertEqual(self.running().workers, ())
        diagnostic = state.DiagnosticEngineState(
            state.HeldDiagnosticObservation('a' * 32, 'b' * 64, 'c' * 64,
                                            ('catalogue_unopenable',)),
            4242, (), state.RestoreNotChecked())
        self.assertIsNone(diagnostic.workers)

    def open_store(self):
        root = str(Path(self.root).resolve() / 'store')
        conn = store_layout.open_catalogue(root, kind='isolated')
        (Path(root) / 'api-service.lock').touch(mode=0o600)
        return root, conn

    def without_ready(self, root, **kwargs):
        with patch.object(state, '_probe_held_diagnostic', return_value=state.HeldProbeOutcome('absent')):
            with patch.object(lifecycle_paths, 'ready_file_path', return_value=self.ready_path):
                return state.engine_state(root, probe=self.fail, lock=store_cli.held_store,
                                          clock=time.monotonic, **kwargs)

    def test_stopped_read_through_non_service_writer(self):
        root, conn = self.open_store()
        with contextlib.closing(conn):
            store_layout.record_stop(conn, 'store', None, 'test operator')
            conn.commit()
            stopped_at = store_layout.open_stops(conn)[0].stopped_at
        wal = Path(str(store_layout.catalogue_path(root)) + '-wal')
        self.assertFalse(wal.exists())
        read = store_layout.open_stops

        def read_while_locked(db):
            with self.assertRaises(store_cli.StoreBusy):
                with store_cli.held_store(root, 'adt store inspect'):
                    self.fail('the status lock was not held through the callback')
            return read(db)

        with patch.object(store_layout, 'open_stops', side_effect=read_while_locked) as opened:
            result = self.without_ready(root)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(result.state, 'stopped')
        self.assertEqual(result.stopped_by, 'test operator')
        self.assertEqual(result.stopped_since, stopped_at.replace('+00:00', 'Z'))
        self.assertEqual(result.restore_observation, state.RestoreClear())
        self.assertFalse(wal.exists())
        with store_cli.held_store(root, 'adt store inspect'):
            pass

    def test_replaced_catalogue_after_writer_start_reads_down(self):
        from relay_engine import api_writer

        root, conn = self.open_store()
        conn.close()
        catalogue = Path(store_layout.catalogue_path(root))
        original = catalogue.stat()
        replacement = catalogue.with_name('replacement.sqlite')
        replacement.write_bytes(catalogue.read_bytes())
        read_declared = api_writer.StoreWriter.read_declared
        refused = []

        def replace_before_read(writer, declared, callback):
            os.replace(replacement, catalogue)
            self.assertNotEqual(catalogue.stat().st_ino, original.st_ino)
            try:
                return read_declared(writer, declared, callback)
            except api_writer.UndeclaredFile as error:
                refused.append(error)
                raise

        with patch.object(api_writer.StoreWriter, 'read_declared', replace_before_read):
            result = self.without_ready(root)
        self.assertEqual(len(refused), 1)
        self.assertEqual((result.state, result.down_reason, result.restore_observation),
                         ('down', 'identity_unavailable', state.RestoreClear()))

    def test_restore_observation_checked_vs_unchecked(self):
        root, conn = self.open_store()
        conn.close()
        for guard_result, expected in (
            (store_backup.UnfinishedRestore('job', 'backup'), state.RestoreUnfinished('job', 'backup')),
            (store_backup.RestoreAmbiguous(('b', 'a')), state.RestoreAmbiguousObservation(('b', 'a'))),
            (OSError('broken recovery'), state.RestoreCheckFailed('OSError')),
        ):
            with self.subTest(expected=expected):
                def guard(selected):
                    self.assertEqual(Path(selected), Path(root))
                    with self.assertRaises(store_cli.StoreBusy):
                        with store_cli.held_store(root, 'adt store inspect'):
                            self.fail('guard ran outside the status lock')
                    if isinstance(guard_result, Exception):
                        raise guard_result
                    return guard_result

                with patch.object(store_backup, 'unfinished_restore', side_effect=guard) as checked:
                    with patch.object(store_layout, 'open_stops') as opened:
                        result = self.without_ready(root)
                self.assertEqual(checked.call_count, 1)
                opened.assert_not_called()
                self.assertEqual(result.restore_observation, expected)
                self.assertEqual((result.state, result.down_reason), ('down', 'restore_blocked'))
        self.assertEqual(self.without_ready(root).restore_observation, state.RestoreClear())
        with store_cli.held_store(root, 'engine'):
            result = self.without_ready(root)
        self.assertEqual((result.state, result.holder.pid), ('busy', os.getpid()))
        self.assertEqual(result.restore_observation, state.RestoreNotChecked())

    def test_engine_state_five_states(self):
        root, conn = self.open_store()
        with contextlib.closing(conn):
            down = self.without_ready(root)
            self.assertEqual((down.state, down.down_reason), ('down', 'ordinary'))
            store_layout.record_stop(conn, 'store', None, 'test operator')
            conn.commit()
        self.assertEqual(self.ready_observation(state.ProbeResult('refused', None, None)).state, 'down')
        states = [down, self.without_ready(root), self.running(),
                  self.ready_observation(state.ProbeResult('timeout', None, None))]
        with store_cli.held_store(root, 'engine'):
            states.append(self.without_ready(root))
        self.assertEqual([result.state for result in states],
                         ['down', 'stopped', 'running', 'not answering', 'busy'])
        for result in states:
            self.assertTrue(result.lines)

    def test_stale_ready_socket_refusal_reads_down(self):
        with (tempfile.TemporaryDirectory(dir='/tmp') as tmp,
              patch.object(lifecycle_paths, 'read_held_locator', return_value=None),
              patch.object(store_layout, 'read_store_id', return_value=self.ready.store_id),
              patch.object(lifecycle_paths, 'ready_file_path', return_value=self.ready_path)):
            for reason in ('missing', 'no-listener'):
                with self.subTest(reason=reason):
                    socket_path = str(Path(tmp) / (reason + '.sock'))
                    if reason == 'no-listener':
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as abandoned:
                            abandoned.bind(socket_path)
                    ready = replace(self.ready, socket=socket_path)
                    with patch.object(api_client, 'read_ready_file', return_value=ready):
                        result = state.engine_state(self.root, probe=state.probe_ready_status,
                                                    lock=self.fail, clock=time.monotonic)
                    self.assertEqual((result.state, result.pid, result.normal_ready_path),
                                     ('down', None, self.ready_path))
            ready = replace(self.ready, socket=str(Path(tmp) / 'silent.sock'))
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(ready.socket)
                listener.listen()
                listener.settimeout(1.0)
                self.assertEqual(state.probe_ready_status(ready, deadline=time.monotonic() + 1.0),
                                 state.ProbeResult('timeout', None, None))
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(1.0)
                    self.assertTrue(peer.recv(4096), 'the silent listener must receive the probe')

    def test_probe_connects_then_reads_engine_status(self):
        payload = {'state': 'running', 'pid': '4242', 'held_causes': [], 'stopped_at': None,
                   'stopped_by': None, 'holder': None, 'projects': []}
        # This handler and graph are test-only until the lifecycle service step.
        op = d.OperationDef('engine.status', d.TypeRef('SchemaArgs'), d.TypeRef('FixtureStatus'),
                            d.TypeRef('ApiError'), 'unsigned', 'pure_observation', 'read_repeat', 'none')
        types = (
            d.TypeDef('FixtureEmpty', d.LiteralSet(('unused',))),
            d.TypeDef('FixtureNull', d.Nullable(d.TypeRef('FixtureEmpty'))),
            d.TypeDef('FixtureList', d.Array(d.TypeRef('FixtureEmpty'), 16)),
            d.TypeDef('FixtureStatus', d.Record(tuple(d.FieldDef(key, d.TypeRef(node)) for key, node in (
                ('state', 'OpaqueId'), ('pid', 'UInt64'), ('held_causes', 'FixtureList'),
                ('stopped_at', 'FixtureNull'), ('stopped_by', 'FixtureNull'),
                ('holder', 'FixtureNull'), ('projects', 'FixtureList'))))),
        )
        component = api_compose.ApiComponent('status_fixture', d.DefinitionGraph(types, (op,), d.TypeRef('ApiError')),
                                             {op.name: lambda *_: payload}, lambda _: object())
        composed = api_compose.compose_components((api_platform.platform_component(), component))
        registry = api_registry.compile_registry(composed.definitions, composed.handlers, (errors.api_error_catalog(),))
        schema = api_schema.export_schema(registry, '3.0')
        answering_build = 'd' * 64
        runtime = api_protocol.RuntimeContext(self.ready.store_id, 'isolated', 'runtime', '3.0.0',
                                              answering_build, True, {'3.0': schema})
        ports = {'engine.status': object()}

        def dispatch(connection, request):
            return api_protocol.dispatch_api(connection, request, runtime, registry, ports)

        fresh = api_protocol.initial_connection_state()
        rejected = dispatch(fresh, api_wire.ApiRequest('1', 'engine.status', {}))
        self.assertEqual(rejected.response['error']['cause']['kind'], 'handshake_required')
        connected = dispatch(fresh, api_wire.ApiRequest('1', 'protocol.connect',
                                                       {'supported': {'min': '3.0', 'max': '3.0'}}))
        rejected = dispatch(connected.state, api_wire.ApiRequest('2', 'service.status', {}))
        self.assertEqual(rejected.response['error']['cause']['kind'], 'unknown_operation')

        # Keep the Unix socket below the Darwin pathname limit.
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))
        ready = api_client.ReadyFile(self.ready_path, str(Path(tmp) / 'a.sock'),
                                     self.ready.store_id, self.ready.build_id, schema.digest, 4242)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(ready.socket)
            listener.listen()
            listener.settimeout(2)

            def serve():
                seen = []
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(2)
                    connection = fresh
                    decoder = api_wire.ApiFrameDecoder()
                    while chunk := peer.recv(4096):
                        for frame in decoder.feed(chunk):
                            request = api_wire.decode_api_frame(frame, registry)
                            seen.append(request.op)
                            result = dispatch(connection, request)
                            connection = result.state
                            response = jcs.jcs_encode(result.response)
                            peer.sendall(len(response).to_bytes(4, 'big') + response)
                return seen

            probe = state.probe_ready_status
            with ThreadPoolExecutor(max_workers=1) as pool:
                served = pool.submit(serve)
                result = probe(ready, deadline=time.monotonic() + 1.0)
                self.assertEqual(served.result(), ['protocol.connect', 'engine.status'])
        self.assertEqual(result, state.ProbeResult('answered', payload, answering_build))

    def test_stale_busy_pointer_invalidation_spends_only_remaining_budget(self):
        mark = [10.0]

        def held(root, *, socket_budget, verified_pid):
            self.assertEqual(root, str(Path(self.root).resolve()))
            self.assertEqual(socket_budget(), 10.5)
            mark[0] = 10.4
            return state.HeldProbeOutcome('stale_safe')

        def normal(ready, *, deadline):
            self.assertIs(ready, self.ready)
            self.assertEqual(deadline, 10.5)
            return state.ProbeResult('timeout', None, None)

        def busy(*_):
            raise store_cli.StoreBusy(None)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(state, '_probe_held_diagnostic', side_effect=held))
            pointer = stack.enter_context(patch.object(lifecycle_paths, 'read_held_locator', return_value=None))
            identity = stack.enter_context(patch.object(store_layout, 'read_store_id',
                                                       return_value=self.ready.store_id))
            stack.enter_context(patch.object(lifecycle_paths, 'ready_file_path', return_value=self.ready_path))
            stack.enter_context(patch.object(api_client, 'read_ready_file', return_value=self.ready))
            stack.enter_context(patch.object(state.time, 'monotonic', side_effect=lambda: mark[0]))
            result = state.engine_state(self.root, probe=normal, lock=busy, clock=lambda: 1000.0,
                                        deadline=10.5)
        self.assertEqual((result.state, result.pid), ('not answering', 4242))
        pointer.assert_called_once()
        identity.assert_called_once()

    def test_offset_clock_does_not_extend_socket_deadline(self):
        build = 'b' * 64
        schema = api_schema.export_schema(api_platform.build_platform().registry, '3.0')
        for held in (True, False):
            with self.subTest(held=held), contextlib.ExitStack() as stack:
                tmp = stack.enter_context(tempfile.TemporaryDirectory(dir='/tmp'))
                socket_path = str(Path(tmp) / 'api.sock')
                ready = replace(self.ready, socket=socket_path)
                locator = lifecycle_paths.HeldLocatorRead(
                    lifecycle_paths.HeldLocatorPaths('a' * 64, '1' * 32, socket_path, 'held', 'current'),
                    build, schema.digest, 8181, ('catalogue_unopenable',))
                stack.enter_context(patch.object(lifecycle_paths, 'read_held_locator',
                                                 return_value=locator if held else None))
                stack.enter_context(patch.object(version, 'fingerprint', return_value=build))
                stack.enter_context(patch.object(store_layout, 'read_store_id', return_value=ready.store_id))
                stack.enter_context(patch.object(lifecycle_paths, 'ready_file_path', return_value=self.ready_path))
                stack.enter_context(patch.object(api_client, 'read_ready_file', return_value=ready))
                listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                listener.bind(socket_path)
                listener.listen()
                listener.settimeout(2)
                done = threading.Event()

                def serve():
                    peer, _ = listener.accept()
                    with peer:
                        # Bound the negative control without relying on the client timeout.
                        done.wait(2)

                with ThreadPoolExecutor(max_workers=1) as pool:
                    server = pool.submit(serve)
                    try:
                        start = time.monotonic()
                        result = state.engine_state(self.root, probe=state.probe_ready_status, lock=self.fail,
                                                    clock=lambda: time.monotonic() + 10_000)
                        elapsed = time.monotonic() - start
                    finally:
                        done.set()
                    server.result()
                self.assertLess(elapsed, 1.5)
                self.assertEqual((result.state, result.pid), ('not answering', None if held else ready.pid))

    def assert_identity_fault_is_unavailable(self, root, reason):
        with (patch.object(store_backup, 'unfinished_restore', return_value=None) as guard,
              patch.object(store_layout, 'open_stops') as read):
            result = self.without_ready(root)
        guard.assert_called_once_with(root)
        read.assert_not_called()
        self.assertEqual((result.state, result.down_reason), ('down', 'identity_unavailable'))
        self.assertEqual(result.restore_observation, state.RestoreClear())
        self.assertIn(reason, result.lines[0])

    def test_wal_catalogue_without_identity_is_unavailable(self):
        root, conn = self.open_store()
        with contextlib.closing(conn):
            self.assertTrue(Path(f'{store_layout.catalogue_path(root)}-wal').is_file())
            conn.execute('DELETE FROM catalogue_identity WHERE id=1').close()
            conn.commit()
            with self.assertRaises(store_layout.LayoutFault) as fault:
                store_layout.read_store_id(root)
            self.assertEqual(fault.exception.cause, 'no-identity')
            self.assert_identity_fault_is_unavailable(root, 'has no identity record')

    def test_other_engine_error_from_identity_read_is_unavailable(self):
        root, conn = self.open_store()
        conn.close()
        error = errors.error_for('E-NO-ROOT', directory=root)
        with patch.object(store_layout, 'read_store_id', side_effect=error) as read:
            self.assert_identity_fault_is_unavailable(root, f'({error.code})')
        read.assert_called_once_with(root)

    def test_stale_safe_acquired_lock_checks_restore_without_identity_or_stops(self):
        root, conn = self.open_store()
        conn.close()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(state, '_probe_held_diagnostic',
                                            return_value=state.HeldProbeOutcome('stale_safe')))
            identity = stack.enter_context(patch.object(store_layout, 'read_store_id'))
            stops = stack.enter_context(patch.object(state, '_read_stops'))
            guard = stack.enter_context(patch.object(store_backup, 'unfinished_restore', wraps=store_backup.unfinished_restore))
            result = state.engine_state(root, probe=self.fail, lock=store_cli.held_store, clock=time.monotonic)
        self.assertEqual((result.state, result.down_reason), ('down', 'identity_unavailable'))
        self.assertEqual(result.restore_observation, state.RestoreClear())
        self.assertIsNone(result.normal_ready_path)
        guard.assert_called_once_with(root)
        identity.assert_not_called()
        stops.assert_not_called()

    def test_held_socket_invalidity_never_borrows_descriptor_pid(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))
        socket_path = str(Path(tmp) / 'h.sock')
        build = 'b' * 64
        scenarios = ('unsafe', 'wrong_build', 'connected_other', 'expired', 'verified')
        for scenario in scenarios:
            with self.subTest(scenario=scenario), contextlib.ExitStack() as stack:
                platform = (_build_platform_with_test_held_arm() if scenario == 'verified'
                            else api_platform.build_platform())
                schema = api_schema.export_schema(platform.registry, '3.0')
                locator = lifecycle_paths.HeldLocatorRead(
                    lifecycle_paths.HeldLocatorPaths('a' * 64, '1' * 32, socket_path, 'held', 'current'),
                    build, schema.digest, 8181, ('catalogue_unopenable',))
                if scenario == 'verified':
                    stack.enter_context(patch.object(api_platform, 'build_platform', return_value=platform))
                identity = stack.enter_context(patch.object(store_layout, 'read_store_id'))
                stack.enter_context(patch.object(version, 'fingerprint',
                                                return_value='f' * 64 if scenario == 'wrong_build' else build))
                if scenario == 'unsafe':
                    stack.enter_context(patch.object(lifecycle_paths, 'read_held_locator',
                                                     side_effect=lifecycle_paths.HeldMetadataUnavailable('unsafe')))
                else:
                    stack.enter_context(patch.object(lifecycle_paths, 'read_held_locator', return_value=locator))
                deadline = time.monotonic() - 1.0 if scenario == 'expired' else None
                if scenario in ('connected_other', 'verified'):
                    listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                    listener.bind(socket_path)
                    listener.listen()
                    listener.settimeout(2)
                    stack.callback(Path(socket_path).unlink)

                    def serve():
                        peer, _ = listener.accept()
                        with peer:
                            peer.settimeout(2)
                            decoder = api_wire.ApiFrameDecoder()
                            frames = []
                            while not frames:
                                chunk = peer.recv(4096)
                                self.assertTrue(chunk, 'held probe closed before sending discovery')
                                frames = decoder.feed(chunk)
                            request = api_wire.strict_json_loads(frames[0])
                            self.assertEqual(request['op'], 'protocol.connect')
                            error = {
                                'code': 'E_API_UNAVAILABLE', 'class': 'unavailable',
                                'cause': {'kind': 'held_identity_unavailable',
                                          'runtime_instance_id': locator.paths.runtime_instance_id,
                                          'build_id': build, 'schema_digest': schema.digest},
                                'remedy': 'inspect_held_store',
                            }
                            response = ({'request_id': request['request_id'], 'error': error}
                                        if scenario == 'verified' else
                                        {'request_id': request['request_id'], 'result': {}})
                            data = jcs.jcs_encode(response)
                            peer.sendall(len(data).to_bytes(4, 'big') + data)

                    pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
                    server = pool.submit(serve)
                result = state.engine_state(self.root, probe=self.fail, lock=self.fail,
                                            clock=time.monotonic, deadline=deadline)
                if scenario in ('connected_other', 'verified'):
                    server.result()
                if scenario == 'verified':
                    self.assertIsInstance(result, state.DiagnosticEngineState)
                    self.assertEqual((result.pid, result.diagnostic.verified_build_id), (8181, build))
                    self.assertIsNone(result.workers)
                else:
                    self.assertEqual((result.state, result.pid, result.normal_ready_path),
                                     ('not answering', None, None))
                    self.assertEqual(result.restore_observation, state.RestoreNotChecked())
                    self.assertIsNone(state.state_json(result)['pid'])
                identity.assert_not_called()

    def test_stuck_private_writer_exits_before_unlock(self):
        root, conn = self.open_store()
        conn.close()
        program = """
import sys
import time
from unittest.mock import patch
from relay_engine import api_writer, lifecycle_paths, lifecycle_state as state, store_cli
root, ready = sys.argv[1:]

class Stuck:
    def __init__(self, root, *, runtime_instance_id): pass
    def start(self): pass
    def read_declared(self, declared, callback): return []
    def settle_private_io(self, deadline):
        assert 0 < deadline - time.monotonic() <= 2
        return False

with patch.object(api_writer, 'StoreWriter', Stuck):
    with patch.object(state, '_probe_held_diagnostic', return_value=state.HeldProbeOutcome('absent')):
        with patch.object(lifecycle_paths, 'ready_file_path', return_value=ready):
            state.engine_state(root, probe=None, lock=store_cli.held_store, clock=time.monotonic)
sys.exit(99)
"""
        result = subprocess.run((sys.executable, '-c', program, root, self.ready_path),
                                capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 75, result.stderr)
        # Process death releases the OS lock, but the status context did not clear the record.
        self.assertIn('"holder":"adt engine status"', (Path(root) / 'api-service.lock').read_text())
        with store_cli.held_store(root, 'adt store inspect'):
            pass
