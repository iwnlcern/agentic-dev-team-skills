"""Observation, terminal rendering and real socket parity for engine status."""
import ast
from contextlib import ExitStack, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime
import errno
import io
import json
import os
from shlex import quote
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from relay_engine import adt_cli, api_client, api_service, api_wire, api_writer, jcs, lifecycle_paths
from relay_engine import lifecycle_cli, lifecycle_lock, lifecycle_state as state
from relay_engine import addresses, errors, operator_terminal, owner_start
from relay_engine import store_backup, store_cli, store_layout, supervision
from relay_engine.tests import test_api_lifecycle_page as page, test_api_service as service
from relay_engine.tests.test_api_provisioning import bytecode_message, bytecode_state, bytecode_written


KEYS = ('state', 'pid', 'held_causes', 'stopped_at', 'stopped_by', 'holder', 'projects')
STAMP = '2026-05-02T17:05:00Z'
BUILD = 'a' * 64
RUNNING = 'The engine is running (process 4242).'
RESTART = (' Run adt engine stop, then adt engine start; if this line repeats, '
           'the store needs the operator.')


UNPRINTABLE_HINT = ("This store's folder name holds characters this terminal cannot show exactly, "
                    "so no command is shown; give its folder to --store-root yourself.")


def _non_folder_ready_fault(reason, root):
    if reason == 'invalid_store_id':
        return (patch.object(store_layout, 'read_store_id', return_value='damaged-store-id'),
                f'The engine store at {quote(os.path.realpath(root))} has an identity record '
                'that is not a store id, so the store is damaged.\n')
    if reason == 'unsupported_platform':
        return (patch.object(lifecycle_paths, 'sys', SimpleNamespace(platform='win32')),
                'adt engine start and adt engine stop run only on macOS and Linux.\n')
    raise AssertionError(reason)


class _StatusCLI:
    def run_status(self, *opts, root=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = adt_cli.main(['engine', 'status', '--store-root', str(root or self.root), *opts])
        self.assertEqual(err.getvalue(), '')
        return code, out.getvalue()

class LifecycleStatusTests(_StatusCLI, unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))

    @staticmethod
    def observations():
        return (
            (state._ordinary('running', RUNNING, pid=4242, store='serving'), 0),
            (state._ordinary('stopped', 'Stopped.', since=STAMP, by='engine_stop|page'), 0),
            (state._ordinary('down', 'Down.', why='ordinary', restore=state.RestoreClear()), 75),
            (state._ordinary('not answering', 'No answer.', pid=4242, path='/ready'), 75),
            (state._busy(state.HolderRecord(31337, 'adt store restore'), None), 75),
        )

    def test_status_json(self):
        expected = (
            ('running', '4242', [], None, None, None, []),
            ('stopped', None, [], STAMP, 'engine_stop|page', None, []),
            ('down', None, [], None, None, None, []),
            ('not_answering', '4242', [], None, None, None, []),
            ('busy', None, [], None, None, {'kind': 'command', 'name': 'adt store restore', 'pid': '31337'}, []),
        )
        for (observation, exit_code), fields in zip(self.observations(), expected):
            with self.subTest(state=observation.state), patch.object(state, 'engine_state', return_value=observation):
                code, line = self.run_status('--json')
                self.assertEqual(code, exit_code)
                self.assertEqual(tuple(json.loads(line)), KEYS)
                self.assertEqual(line, json.dumps(dict(zip(KEYS, fields)), separators=(',', ':')) + '\n')

    def test_status_exit_codes(self):
        unavailable = (
            state._unavailable(why='identity_unavailable'),
            state._ordinary('not answering', 'The engine for the held store is not answering.'),
        )
        for observation, expected in (*self.observations(), *((item, 1) for item in unavailable)):
            with self.subTest(state=observation.state, line=observation.lines), patch.object(
                    state, 'engine_state', return_value=observation):
                code, text = self.run_status()
                self.assertEqual(code, expected)
                if observation.state == 'stopped':
                    self.assertTrue(text.endswith(f'. Start it with: adt engine start --store-root {quote(self.root)}\n'))
                else:
                    self.assertEqual(text, '\n'.join(observation.lines) + '\n')

    def test_status_exit_codes_follow_observer_branches(self):
        ready = SimpleNamespace(store_id='b' * 32, pid=4242)
        status = dict(zip(KEYS, ('running', '4242', [], None, None, None, [])))
        for name, expected, spelling in (
            ('answered', 0, 'running'), ('stopped', 0, 'stopped'),
            ('diagnostic', 0, 'running'), ('ordinary_down', 75, 'down'),
            ('restore', 75, 'down'), ('restore_ambiguous', 75, 'down'),
            ('restore_check_failed', 75, 'down'), ('refused', 75, 'down'),
            ('malformed', 75, 'down'), ('ready_path_error', 1, 'down'),
            ('status_lock_fault', 1, 'down'), ('normal_lock_fault', 75, 'down'),
            ('identity_missing', 1, 'down'),
            ('stale_safe', 1, 'down'), ('timeout', 75, 'not_answering'),
            ('invalid_unavailable', 1, 'not_answering'), ('timed_out', 1, 'not_answering'),
            ('busy', 75, 'busy'),
        ):
            def held(root, *, socket_budget, verified_pid):
                if name == 'diagnostic':
                    verified_pid(4242)
                    diagnostic = state.HeldDiagnosticObservation('a' * 32, BUILD, 'c' * 64,
                                                                  ('catalogue_unopenable',))
                    return state.HeldProbeOutcome('verified', diagnostic)
                if name == 'status_lock_fault':
                    return state.HeldProbeOutcome('stale_safe')
                kind = name if name in ('stale_safe', 'invalid_unavailable', 'timed_out') else 'absent'
                return state.HeldProbeOutcome(kind)

            with (self.subTest(branch=name),
                  patch.object(state, '_probe_held_diagnostic', side_effect=held),
                  patch.object(store_layout, 'read_store_id', return_value=ready.store_id) as identity,
                  patch.object(lifecycle_paths, 'ready_file_path', return_value='/ready') as path,
                  patch.object(api_client, 'read_ready_file', return_value=ready) as ready_reader,
                  patch.object(state, 'probe_ready_status') as probe,
                  patch.object(store_cli, 'held_store', side_effect=lambda *_: nullcontext()) as lock,
                  patch.object(store_backup, 'unfinished_restore', return_value=None) as restore,
                  patch.object(state, '_read_offline_status', return_value=((), ())) as offline):
                if name in ('answered', 'malformed'):
                    probe.return_value = state.ProbeResult('answered', status if name == 'answered' else {}, BUILD)
                elif name in ('refused', 'timeout'):
                    probe.return_value = state.ProbeResult(name, None, None)
                else:
                    ready_reader.side_effect = api_client.LocalRefusal('ready_file_invalid')
                if name == 'stopped':
                    offline.return_value = ((SimpleNamespace(scope='store', stopped_at=STAMP,
                                                             stopped_by='operator'),), ())
                elif name == 'identity_missing':
                    identity.side_effect = store_layout.LayoutFault('missing')
                elif name == 'ready_path_error':
                    path.side_effect = OSError('ready path not available')
                elif name in ('status_lock_fault', 'normal_lock_fault'):
                    lock.side_effect = OSError('status lock not available')
                elif name == 'restore':
                    restore.return_value = store_backup.UnfinishedRestore('job', 'backup')
                elif name == 'restore_ambiguous':
                    restore.side_effect = store_backup.RestoreAmbiguous(('job-1', 'job-2'))
                elif name == 'restore_check_failed':
                    restore.side_effect = OSError('restore check failed')
                elif name == 'busy':
                    lock.side_effect = store_cli.StoreBusy(None)
                code, line = self.run_status('--json')
                self.assertEqual((code, json.loads(line)['state']), (expected, spelling))
                if name == 'identity_missing':
                    self.assertEqual(self.run_status(), (1, f'No engine store at {os.path.realpath(self.root)}.\n'))
                if name == 'restore':
                    with patch.object(api_writer, 'read_stop_records', return_value=()) as records:
                        self.assertEqual(self.run_status()[0], 75)
                        records.assert_called_once_with(self.root)

    def test_status_held_cause_lines(self):
        # The ready projection says serving. The normal answered probe says held.
        # A held store does not reach phase 2, so it serves no project.
        ready = SimpleNamespace(store_id='b' * 32, pid=4242, store_state='serving', held_causes=())
        answered = dict(zip(KEYS, ('running', '4242',
                                  ['store_job_open', 'catalogue_faulted', 'ingest_fault'],
                                  None, None, None, [])))
        with (patch.object(state, '_probe_held_diagnostic', return_value=state.HeldProbeOutcome('absent')),
              patch.object(store_layout, 'read_store_id', return_value=ready.store_id),
              patch.object(lifecycle_paths, 'ready_file_path', return_value='/ready'),
              patch.object(api_client, 'read_ready_file', return_value=ready),
              patch.object(state, 'probe_ready_status', return_value=state.ProbeResult('answered', answered, BUILD))
              as probe):
            code, text = self.run_status()
            self.assertEqual(code, 0)
            suffix = f' --store-root {quote(self.root)}'
            isolated_restart = (f' Run adt engine stop{suffix}, then adt engine start{suffix}; '
                                'if this line repeats, the store needs the operator.')
            self.assertEqual(text.splitlines(), [
                RUNNING + ' The store is held: store_job_open, catalogue_faulted, ingest_fault.',
                'The engine store is held (store_job_open).' + isolated_restart,
                "The engine's catalogue faulted." + isolated_restart,
                "The engine's startup ingest failed." + isolated_restart,
            ])
            with patch.object(store_layout, 'production_root', return_value=Path(self.root)):
                self.assertEqual(self.run_status(), (0, text.replace(isolated_restart, RESTART)))
            probe.return_value = state.ProbeResult('answered', dict(answered, held_causes=[]), BUILD)
            self.assertEqual(self.run_status(), (0, RUNNING + '\n'))
            self.assertEqual(probe.call_count, 3)

    def test_diagnostic_status_json_closed_order(self):
        # Held branch plan r3 line 62 pins this exact ordered key set.
        diagnostic = state.HeldDiagnosticObservation('a' * 32, BUILD, 'c' * 64, ('catalogue_unopenable',))
        observation = state.DiagnosticEngineState(diagnostic, 4242, ('Diagnostic.',), state.RestoreNotChecked())
        expected = {'format': 'adt-engine-diagnostic-status-v1', 'state': 'running',
                    'mode': 'held_diagnostic', 'pid': '4242', 'runtime_instance_id': 'a' * 32,
                    'build_id': BUILD, 'schema_digest': 'c' * 64, 'held_causes': ['catalogue_unopenable'],
                    'projects': None, 'workers': None, 'stopped_at': None, 'stopped_by': None}
        with patch.object(state, 'engine_state', return_value=observation):
            self.assertEqual(self.run_status('--json'),
                             (0, json.dumps(expected, separators=(',', ':')) + '\n'))
            code, text = self.run_status()
            self.assertEqual(code, 0)
            self.assertIn(BUILD, text)
            self.assertIn('c' * 64, text)

    def test_unknown_observation_does_not_suggest_start(self):
        malformed = state._ordinary('running', RUNNING, pid=4242, store='serving')
        object.__setattr__(malformed, 'pid', 0)
        for observation in ({'state': 'down'}, malformed):
            with patch.object(state, 'engine_state', return_value=observation):
                code, text = self.run_status()
            self.assertEqual(code, 1)
            self.assertNotIn('adt engine start', text)

    def test_status_uses_default_store_root(self):
        out = io.StringIO()
        observation = state._ordinary('running', RUNNING, pid=4242, store='serving')
        with (redirect_stdout(out), patch.object(store_layout, 'production_root', return_value=Path(self.root)),
              patch.object(state, 'engine_state', return_value=observation) as observe):
            self.assertEqual(adt_cli.main(['engine', 'status']), 0)
        self.assertEqual(observe.call_args.args, (self.root,))
        self.assertEqual(out.getvalue(), RUNNING + '\n')

    def test_printed_stop_time(self):
        from relay_engine.lifecycle_cli import printed_stop_time

        zone = ZoneInfo('America/Los_Angeles')
        now = datetime(2026, 1, 10, 12, tzinfo=zone)
        local = lambda instant: instant.astimezone(zone)
        for stored, expected in (('2026-01-10T17:05:00Z', '2026-01-10 09:05'),
                                 ('2026-07-10T17:05:00+00:00', '2026-07-10 10:05'),
                                 ('2026-07-10 17:05:00', '2026-07-10 17:05:00')):
            with self.subTest(stored=stored):
                self.assertEqual(printed_stop_time(stored, now=now, to_local=local), expected)
        self.assertEqual(printed_stop_time('2026-01-10T17:05:00Z', now=now, to_local=local, form='today'),
                         '09:05 today')

    def test_status_projects_keep_order_quoting_and_unicode(self):
        projects = (
            state.ProjectLine('p1', 'Étoile', 'served', None),
            state.ProjectLine('p2', 'launch', 'not_served_yet', None),
            state.ProjectLine('p3', 'oak grove', 'stopped', STAMP),
        )
        observation = state._ordinary('running', RUNNING, pid=4242, store='serving', projects=projects)
        with (patch.object(state, 'engine_state', return_value=observation),
              patch.object(lifecycle_cli, 'printed_stop_time', return_value='2026-05-02 10:05')):
            isolated = Path(self.root) / "builder's store"
            isolated.mkdir()
            expected = (RUNNING + '\n'
                             'Project Étoile is served.\n'
                             'Project launch is not served yet; the engine is still starting it.\n'
                             "Project oak grove is stopped since 2026-05-02 10:05. "
                             "Start it with: adt engine start --project 'oak grove'")
            self.assertEqual(self.run_status(root=isolated),
                             (0, expected + f' --store-root {quote(str(isolated))}\n'))
            with patch.object(store_layout, 'production_root', return_value=isolated):
                self.assertEqual(self.run_status(root=isolated), (0, expected + '\n'))
            code, line = self.run_status('--json')
        self.assertEqual(code, 0)
        self.assertEqual([row['name'] for row in json.loads(line)['projects']],
                         ['Étoile', 'launch', 'oak grove'])
        self.assertIn('"name":"Étoile"', line)

    def test_status_stopped_line_formats_the_stored_instant(self):
        stopped = state._ordinary('stopped', 'Not the displayed line.', since=STAMP, by='operator')
        to_local = lambda instant: instant.astimezone(ZoneInfo('America/Los_Angeles'))
        format_time = lifecycle_cli.printed_stop_time
        with (patch.object(state, 'engine_state', return_value=stopped),
              patch.object(store_layout, 'production_root', return_value=Path(self.root)),
              patch.object(lifecycle_cli, 'printed_stop_time',
                           side_effect=lambda stored: format_time(stored, to_local=to_local)) as convert):
            self.assertEqual(self.run_status(), (0, 'The engine is stopped since 2026-05-02 10:05. '
                                                 'Start it with: adt engine start\n'))
        convert.assert_called_once_with(STAMP)

    def test_status_suppresses_commands_for_unprintable_root(self):
        root = Path(self.root) / 'builder\tstore'
        root.mkdir()
        since = '2026-05-02 10:05'
        stopped = state._ordinary('stopped', 'Stopped.', since=STAMP, by='operator')
        project = state.ProjectLine('p1', 'alpha', 'stopped', STAMP)
        running = state._ordinary('running', RUNNING, pid=4242, store='serving', projects=(project,))
        for observation, lines in (
                (stopped, [f'The engine is stopped since {since}.', UNPRINTABLE_HINT]),
                (running, [RUNNING, f'Project alpha is stopped since {since}.', UNPRINTABLE_HINT])):
            with (self.subTest(state=observation.state),
                  patch.object(state, 'engine_state', return_value=observation),
                  patch.object(lifecycle_cli, 'printed_stop_time', return_value=since)):
                code, text = self.run_status(root=root)
                self.assertEqual((code, text.splitlines()), (0, lines))

    def test_held_status_suppresses_both_commands_for_unprintable_root(self):
        root = Path(self.root) / 'builder\tstore'
        root.mkdir()
        held = state._ordinary('running', RUNNING, pid=4242, store='held',
                               causes=('catalogue_faulted', 'ingest_fault'))
        with patch.object(state, 'engine_state', return_value=held):
            code, text = self.run_status(root=root)
        self.assertEqual((code, text.splitlines()), (0, [
            RUNNING, "The engine's catalogue faulted.", "The engine's startup ingest failed.", UNPRINTABLE_HINT,
        ]))

    def test_status_keeps_command_for_printable_non_ascii_root(self):
        root = Path(self.root) / 'café store'
        root.mkdir()
        stopped = state._ordinary('stopped', 'Stopped.', since=STAMP, by='operator')
        with patch.object(state, 'engine_state', return_value=stopped):
            code, text = self.run_status(root=root)
        self.assertEqual(code, 0)
        self.assertTrue(text.endswith(f'. Start it with: adt engine start --store-root {quote(str(root))}\n'),
                        text)

    def test_store_start_hint_quotes_path_root(self):
        root = Path(self.root) / "builder's store"
        self.assertEqual(state.store_start_command(root),
                         f'adt engine start --store-root {quote(str(root))}')

    def test_only_root_validation_refusals_are_rendered(self):
        for failure in (FileNotFoundError('observer'), NotADirectoryError('observer'),
                        ValueError('observer'), RuntimeError('observer'), OSError('observer')):
            with self.subTest(failure=type(failure).__name__):
                with (patch.object(state, 'engine_state', side_effect=failure),
                      redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr,
                      self.assertRaises(type(failure)) as raised):
                    adt_cli.main(['engine', 'status', '--store-root', self.root])
                self.assertIs(raised.exception, failure)
                self.assertEqual((stdout.getvalue(), stderr.getvalue()), ('', ''))
        invalid = self.root + '\0'
        with patch.object(state, 'engine_state') as observer:
            self.assertEqual(self.run_status(root=invalid), (
                1, f'The engine store at {self.root}\\u0000 could not be read (ValueError). Run this command again.\n',
            ))
        observer.assert_not_called()

    def test_status_prints_stop_records_whole_in_order(self):
        observation = state._ordinary('running', RUNNING, pid=4242, store='serving')
        job = api_writer.AbandonedWork('job', 'callee', 'job-1', ('alpha',),
                                       ('ledger\tarchive.sqlite3',), 'not_yet_known')
        abandoned_read = api_writer.AbandonedWork('read', 'read', 'read-1', ('beta',),
                                                  ('ledger.sqlite3',), 'read_left_running')
        left = api_writer.StopRecord('a' * 32, '2026-01-01T00:00:00Z', (job, abandoned_read))
        right = api_writer.StopRecord('b' * 32, '2026-01-02T00:00:00Z', ())
        records = (left, right)
        with (patch.object(state, 'engine_state', return_value=observation),
              patch.object(api_writer, 'read_stop_records', return_value=records) as read):
            code, text = self.run_status()
            read.assert_called_once_with(self.root)
            read.reset_mock()
            self.assertEqual(self.run_status('--json')[0], 0)
            read.assert_not_called()
        self.assertEqual(code, 0)
        heading = 'An earlier stop left work unfinished:'
        expected = '\n'.join([RUNNING, '', heading, *api_writer.stop_record_lines(left),
                              '', heading, *api_writer.stop_record_lines(right), ''])
        self.assertEqual(text, expected)
        for index, record in reversed(tuple(enumerate(records))):
            api_writer._write_stop_record(Path(self.root) / 'writer' / f'stop-{index}.json', record)
        with patch.object(state, 'engine_state', return_value=observation):
            self.assertEqual(self.run_status(), (0, expected))

    def test_status_stop_record_failure_preserves_observed_exit(self):
        running = state._ordinary('running', RUNNING, pid=4242, store='serving')
        down = state._ordinary('down', 'Down.', why='ordinary', restore=state.RestoreClear())
        record = api_writer.StopRecord('a' * 32, STAMP, ())
        for observation, exit_code in ((running, 0), (down, 75)):
            for source, failure in (
                ('read_stop_records', json.JSONDecodeError('private text', '', 0)),
                ('read_stop_records', KeyError('private field')),
                ('stop_record_lines', ValueError('private text')),
            ):
                with (self.subTest(state=observation.state, source=source, error=type(failure).__name__),
                      patch.object(state, 'engine_state', return_value=observation),
                      patch.object(api_writer, 'read_stop_records', return_value=(record,)) as read,
                      patch.object(api_writer, 'stop_record_lines', return_value=()) as render):
                    (read if source == 'read_stop_records' else render).side_effect = failure
                    self.assertEqual(self.run_status('--json')[0], exit_code)
                    read.assert_not_called()
                    self.assertEqual(self.run_status(), (exit_code, observation.lines[0] + '\n' +
                                    f'The stop records could not be shown ({type(failure).__name__}).\n'))

    def test_entrypoint_missing_root_exits_one(self):
        missing = str(Path(self.root) / 'no store')
        adt = Path(__file__).resolve().parents[2] / 'adt'
        result = subprocess.run([sys.executable, str(adt), 'engine', 'status', '--store-root', missing],
                                capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, f'No engine store at {missing}.\n', ''))


class LifecycleStatusSocketTests(_StatusCLI, unittest.TestCase):
    setUp = page.LifecyclePageTests.setUp
    start = page.LifecyclePageTests.start

    def test_engine_status_read_matches_cli(self):
        self.start()
        with (closing(store_layout.open_catalogue(self.root)) as db, db,
              patch.object(store_layout, 'datetime') as clock):
            clock.now.return_value.isoformat.return_value = '2026-05-02T17:05:00+00:00'
            store_layout.record_stop(db, 'project', page.P, 'project_stop|terminal')
        with closing(service.Connection(self.ready.socket)) as conn:
            with patch.object(state, 'probe_ready_status', side_effect=AssertionError('handler probed itself')):
                conn.sock.sendall(service.frame('engine.status', {}, 2))
                size = int.from_bytes(service.exact(conn.sock, 4), 'big')
                raw = service.exact(conn.sock, size)
        result = api_wire.strict_json_loads(raw)
        self.assertEqual(raw, jcs.jcs_encode(result))
        self.assertEqual(result['request_id'], '2')
        self.assertIn('result', result)
        code, line = self.run_status('--json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(line), result['result'])
        self.assertEqual(line, (
            f'{{"state":"running","pid":"{os.getpid()}","held_causes":[],"stopped_at":null,'
            '"stopped_by":null,"holder":null,"projects":['
            f'{{"project_id":"{page.P}","name":"alpha","state":"stopped","stopped_since":"{STAMP}"}}]}}\n'
        ))


class LifecycleActTests(_StatusCLI, unittest.TestCase):
    setUp = page.LifecyclePageTests.setUp

    def run_act(self, act, project=None, *, manager_start=None):
        argv = ['engine', act, '--store-root', str(self.root)]
        if project is not None:
            argv += ['--project', project]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            hooks = {} if manager_start is None else {'manager_start': manager_start}
            code = adt_cli.main(argv, lifecycle_hooks=hooks)
        return code, out.getvalue(), err.getvalue()

    def confirm(self):
        from relay_engine.operator_terminal import OperatorPrincipal
        return patch.object(lifecycle_cli, '_confirm_local', create=True,
                            return_value=OperatorPrincipal('terminal'))

    def stops(self):
        with closing(store_layout.open_catalogue(self.root)) as db:
            return [(row.scope, row.project_id, row.stopped_by)
                    for row in store_layout.open_stops(db)]

    def cold_start_output(self, project_id):
        return ('The engine is not running.\n'
                f'To start it in this terminal: adt engine run --store-root '
                f'{quote(os.path.realpath(self.root))} --project-id {quote(project_id)}\n')

    def test_cold_status_production_single_active_project(self):
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            store_layout.reserve_project(db, page.Q, 'pending', 2)
        with (patch.object(store_layout, 'production_root', return_value=self.root),
              patch.object(owner_start, 'startable_projects', return_value=(page.P,), create=True) as read):
            self.assertEqual(self.run_status(), (75, self.cold_start_output(page.P)))
            read.assert_called_once_with(os.path.realpath(self.root), (page.P,))

    def test_cold_status_production_multiple_active_projects(self):
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            store_layout.reserve_project(db, page.Q, 'beta', 2)
            store_layout.activate_project(db, page.Q)
        with (patch.object(store_layout, 'production_root', return_value=self.root),
              patch.object(owner_start, 'startable_projects', return_value=(page.P, page.Q), create=True)):
            self.assertEqual(self.run_status(), (
                75, self.cold_start_output('PROJECT_ID')
                + f'Projects that can start: alpha ({page.P}), beta ({page.Q})\n'))

    def test_cold_status_isolated_store(self):
        self.assertEqual(self.run_status(), (
            75, 'The engine is not running.\n'
            "This alpha has no command that starts an engine for a store outside your home's .adt folder.\n"))

    def test_symlinked_production_leaf_does_not_offer_an_unrunnable_start(self):
        alias = self.root.parent / '.adt'
        alias.symlink_to(self.root, target_is_directory=True)
        remedy = ('The engine is not running.\n'
                  "This alpha has no command that starts an engine for a store outside your home's .adt folder.\n")
        with patch.object(store_layout, 'production_root', return_value=alias):
            self.assertEqual(self.run_status(root=alias), (75, remedy))
            with closing(store_layout.open_catalogue(self.root)) as db, db:
                db.execute("UPDATE catalogue_identity SET kind='production' WHERE id=1").close()
            with self.confirm():
                self.assertEqual(self.run_act('stop', 'alpha')[0], 0)
                self.assertEqual(self.run_act('start', 'alpha'), (1, 'Project alpha is started.\n' + remedy, ''))
                self.assertEqual(self.stops(), [])
                self.assertEqual(self.run_act('start', 'alpha'), (1, remedy, ''))

    def test_cold_status_accepts_a_symlinked_home(self):
        leaf = self.root.parent / '.adt'
        self.root.rename(leaf)
        self.root.symlink_to(leaf, target_is_directory=True)
        home_alias = self.root.parent / 'linked home'
        home_alias.symlink_to(self.root.parent, target_is_directory=True)
        configured = home_alias / '.adt'
        with (patch.object(store_layout, 'production_root', return_value=configured),
              patch.object(owner_start, 'startable_projects', return_value=(page.P,)) as read):
            self.assertEqual(self.run_status(root=configured), (75, self.cold_start_output(page.P)))
            read.assert_called_once_with(os.path.realpath(leaf), (page.P,))

    def test_cold_store_with_no_startable_projects_has_no_run_line(self):
        with (patch.object(store_layout, 'production_root', return_value=self.root),
              patch.object(owner_start, 'startable_projects', return_value=(), create=True)):
            self.assertEqual(self.run_status(), (
                75, 'The engine is not running.\n'
                'No active project in this store has a restart record that adt engine run '
                'can use, so it cannot start this store in this alpha.\n'))

    def test_cold_status_remedy_does_not_run_when_receipt_guard_is_busy(self):
        held_store = store_cli.held_store
        startable = getattr(owner_start, 'startable_projects', lambda *_: None)

        @contextmanager
        def handoff(root, command):
            with held_store(root, command):
                yield
                # The reader must not run until this lifecycle lock is closed.
                self.assertFalse(read.called)
            hold.enter_context(store_layout.IncumbentGuard.acquire(root))

        with (ExitStack() as hold,
              patch.object(store_layout, 'production_root', return_value=self.root),
              patch.object(owner_start, 'startable_projects', create=True, side_effect=startable) as read,
              patch.object(store_cli, 'held_store', side_effect=handoff)):
            self.assertEqual(self.run_status(), (
                75, "The engine is not running.\nThe engine's store is in use, so this command cannot tell "
                'which project can start it; run it again in a moment.\n'))
            read.assert_called_once_with(os.path.realpath(self.root), (page.P,))

    def test_project_start_without_receipt_names_a_verified_alternative(self):
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            db.execute("UPDATE catalogue_identity SET kind='production' WHERE id=1").close()
            store_layout.reserve_project(db, page.Q, 'beta', 2)
            store_layout.activate_project(db, page.Q)
        with (patch.object(store_layout, 'production_root', return_value=self.root),
              patch.object(owner_start, 'startable_projects', return_value=(page.P,), create=True)):
            before, run = self.cold_start_output(page.P).splitlines()
            self.assertEqual(self.run_act('start', 'beta'), (
                1, f'{before}\nProject beta has no restart record yet, so the start uses another project.\n'
                f'{run}\n', ''))

    def test_project_start_does_not_suggest_run_while_store_stop_is_open(self):
        with self.confirm():
            self.assertEqual(self.run_act('stop', 'alpha')[0], 0)
            self.assertEqual(self.run_act('stop')[0], 0)
            code, out, err = self.run_act('start', 'alpha')
        self.assertEqual((code, err), (1, ''))
        self.assertEqual(out.splitlines()[0], 'Project alpha is started.')
        self.assertEqual(len(out.splitlines()), 2)
        self.assertTrue(out.splitlines()[1].startswith('The engine is stopped since '))
        self.assertTrue(out.splitlines()[1].endswith(
            f'. Start it with: adt engine start --store-root {quote(os.path.realpath(self.root))}'))
        self.assertEqual(self.stops(), [('store', None, 'engine_stop|terminal')])

    def test_project_start_before_any_project_stop_names_the_stopped_store(self):
        with self.confirm():
            self.assertEqual(self.run_act('stop')[0], 0)
        exit_code, status = self.run_status()
        self.assertEqual(exit_code, 0)
        self.assertTrue(status.startswith('The engine is stopped since '))
        self.assertTrue(status.endswith(
            f'. Start it with: adt engine start --store-root {quote(os.path.realpath(self.root))}\n'))
        with patch.object(lifecycle_cli, '_confirm_local',
                          side_effect=AssertionError('no project stop to clear')):
            self.assertEqual(self.run_act('start', 'alpha'), (1, status, ''))
        self.assertEqual(self.stops(), [('store', None, 'engine_stop|terminal')])

    def test_uncertain_store_start_does_not_offer_run(self):
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            db.execute("UPDATE catalogue_identity SET kind='production' WHERE id=1").close()
            store_layout.record_stop(db, 'store', None, 'engine_stop|page')
        manager = Mock(return_value=False)
        with (patch.object(store_layout, 'production_root', return_value=self.root), self.confirm(),
              patch.object(owner_start, 'startable_projects', return_value=(page.P,)) as read,
              patch.object(api_writer, 'record_lifecycle_act', return_value='not_known')):
            self.assertEqual(self.run_act('start', manager_start=manager), (
                75, 'The start was sent, but the engine could not yet confirm that it was recorded.\n'
                "adt engine status shows the engine's state.\n", ''))
            read.assert_not_called()
            manager.assert_not_called()
        self.assertEqual(self.stops(), [('store', None, 'engine_stop|page')])

    def test_cold_start_missing_named_project_uses_id_and_lists_only_verified_routes(self):
        absent = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        present = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
        active = (SimpleNamespace(project_id=page.P, name='alpha', state='active'),
                  SimpleNamespace(project_id=page.Q, name='beta', state='active'),
                  SimpleNamespace(project_id=present, name='no receipt', state='active'))
        with (patch.object(store_layout, 'production_root', return_value=self.root),
              patch.object(owner_start, 'startable_projects', return_value=(page.P, page.Q))):
            for project_id, name in ((absent, absent), (present, 'no receipt')):
                with self.subTest(project_id=project_id):
                    self.assertEqual(state.cold_start_lines(os.path.realpath(self.root), active, project_id), (
                        f'Project {name} has no restart record yet, so the start uses another project.',
                        self.cold_start_output('PROJECT_ID').splitlines()[-1],
                        f'Projects that can start: alpha ({page.P}), beta ({page.Q})',
                    ))

    def test_cold_start_production_uses_store_or_named_project(self):
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            db.execute("UPDATE catalogue_identity SET kind='production' WHERE id=1").close()
            store_layout.reserve_project(db, page.Q, 'beta', 2)
            store_layout.activate_project(db, page.Q)
        with (patch.object(store_layout, 'production_root', return_value=self.root),
              patch.object(owner_start, 'startable_projects', return_value=(page.P, page.Q), create=True)):
            for project, project_id, listing in (
                    (None, 'PROJECT_ID', f'Projects that can start: alpha ({page.P}), beta ({page.Q})\n'),
                    ('beta', page.Q, '')):
                with self.subTest(project=project, stopped=False):
                    self.assertEqual(self.run_act('start', project),
                                     (1, self.cold_start_output(project_id) + listing, ''))
                with self.subTest(project=project, stopped=True), self.confirm():
                    self.assertEqual(self.run_act('stop', project)[0], 0)
                    prefix = 'The engine is started.' if project is None else 'Project beta is started.'
                    self.assertEqual(self.run_act('start', project),
                                     (1, prefix + '\n' + self.cold_start_output(project_id) + listing, ''))
                    self.assertEqual(self.stops(), [])

    def test_cold_start_isolated_store_and_project(self):
        remedy = ('The engine is not running.\n'
                  "This alpha has no command that starts an engine for a store outside your home's .adt folder.\n")
        for project, prefix in ((None, 'The engine is started.'), ('alpha', 'Project alpha is started.')):
            with self.subTest(project=project, stopped=False):
                self.assertEqual(self.run_act('start', project), (1, remedy, ''))
            with self.subTest(project=project, stopped=True), self.confirm():
                self.assertEqual(self.run_act('stop', project)[0], 0)
                self.assertEqual(self.run_act('start', project), (1, prefix + '\n' + remedy, ''))
                self.assertEqual(self.stops(), [])

    def test_lifecycle_source_never_names_serve_as_start_remedy(self):
        for module in (lifecycle_cli, state):
            with self.subTest(module=module.__name__):
                self.assertNotIn('adt engine serve', Path(module.__file__).read_text(encoding='utf-8'))

    def test_lifecycle_source_has_no_bare_start_stop_hints(self):
        for path in sorted(Path(lifecycle_cli.__file__).parent.glob('lifecycle_*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            approved = set()
            if path.name == 'lifecycle_state.py':
                for node in tree.body:
                    if isinstance(node, ast.FunctionDef) and node.name == 'lifecycle_command':
                        approved.update(ast.walk(node))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or node in approved:
                    continue
                if (path.name == 'lifecycle_paths.py' and node.value ==
                        'adt engine start and adt engine stop run only on macOS and Linux.'):
                    continue  # This is a platform limitation, not advice to run a command.
                if 'adt engine start' in node.value or 'adt engine stop' in node.value:
                    self.fail(f'Lifecycle command outside its renderer: {path.name}:{node.lineno}: {node.value!r}')

    def test_stop_answer_suppresses_command_for_unprintable_root(self):
        root = self.root.with_name('builder\tstore')
        self.root.rename(root)
        self.root = root
        with self.confirm():
            code, text, err = self.run_act('stop', 'alpha')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(text.splitlines()[0], 'Project alpha is stopped.')
        self.assertEqual(text.splitlines()[-1], UNPRINTABLE_HINT)
        self.assertNotIn('adt engine start', text)
        self.assertEqual(self.stops(), [('project', page.P, 'project_stop|terminal')])

    def test_cold_run_hint_requires_a_lossless_root(self):
        route = SimpleNamespace(project_id=page.P, name='alpha', state='active')
        for name in ('builder\tstore', 'café store'):
            root = str(self.root.parent.resolve() / name)
            with (self.subTest(name=name),
                  patch.object(store_layout, 'production_root', return_value=Path(root)),
                  patch.object(owner_start, 'startable_projects', return_value=(page.P,))):
                expected = ((UNPRINTABLE_HINT,) if '\t' in name else
                            (f'To start it in this terminal: adt engine run --store-root {quote(root)} '
                             f'--project-id {page.P}',))
                self.assertEqual(state.cold_start_lines(root, (route,)), expected)

    def test_store_stop_twice_names_the_isolated_root(self):
        with self.confirm() as confirm:
            self.assertEqual(self.run_act('stop'), (0, 'The engine is stopped.\n', ''))
            code, out, err = self.run_act('stop')
        self.assertEqual((code, err), (1, ''))
        self.assertTrue(out.startswith('The engine is stopped since '), out)
        self.assertTrue(out.endswith(f'. Start it with: adt engine start --store-root '
                                     f'{quote(os.path.realpath(self.root))}\n'), out)
        confirm.assert_called_once()

    def test_project_argument_by_name(self):
        with self.confirm() as confirm:
            code, out, err = self.run_act('stop', 'alpha')
            self.assertEqual((code, err), (0, ''))
            self.assertIn('Project alpha is stopped.', out)
            self.assertEqual(confirm.call_args.args[:2], ('project_stop', {'project_id': page.P}))
            self.assertEqual(self.stops(), [('project', page.P, 'project_stop|terminal')])
            code, out, err = self.run_act('start', page.P)
            self.assertEqual((code, out.splitlines()[0], err), (1, 'Project alpha is started.', ''))
            self.assertEqual(confirm.call_args.args[:2], ('project_start', {'project_id': page.P}))
            self.assertEqual(self.stops(), [])

    def test_stop_already_stopped_asks_nothing(self):
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            store_layout.record_stop(db, 'project', page.P, 'project_stop|page')
        with self.confirm() as confirm:
            code, out, err = self.run_act('stop', 'alpha')
        self.assertEqual((code, err), (1, ''))
        self.assertIn('already stopped', out)
        self.assertIn(f'To start it again: adt engine start --project alpha --store-root '
                      f'{quote(os.path.realpath(self.root))}\n', out)
        confirm.assert_not_called()
        self.assertEqual(self.stops(), [('project', page.P, 'project_stop|page')])

    def test_ctrl_c_during_lock_taken_read_clears_holder(self):
        for boundary in ('_guard_lines', '_offline_snapshot'):
            with (self.subTest(boundary=boundary),
                  patch.object(lifecycle_cli, boundary, side_effect=KeyboardInterrupt)):
                try:
                    result = self.run_act('stop', 'alpha')
                except KeyboardInterrupt:
                    self.fail('CLI did not render cancellation')
                self.assertEqual(result, (130, 'Not stopped: you cancelled. Nothing changed.\n', ''))
                self.assertIsNone(lifecycle_lock.read_record(self.root / store_layout._INCUMBENT_LOCK))
                with store_cli.held_store(self.root, 'adt engine stop'):
                    self.assertIsNotNone(lifecycle_lock.read_record(self.root / store_layout._INCUMBENT_LOCK))
                self.assertEqual(self.stops(), [])

    def test_ctrl_c_during_offline_record_reports_possible_send(self):
        lock = self.root / store_layout._INCUMBENT_LOCK

        def interrupt_record(*args, **kwargs):
            self.assertIsNotNone(lifecycle_lock.read_record(lock))
            raise KeyboardInterrupt

        with (self.confirm(), patch.object(api_writer, 'record_lifecycle_act',
                                           side_effect=interrupt_record) as record):
            try:
                result = self.run_act('stop', 'alpha')
            except KeyboardInterrupt:
                self.fail("CLI did not render cancellation after possible send")
            self.assertEqual(result, (
                130, "Cancelled, but the request may already have been sent.\n"
                     "adt engine status shows the project's state.\n", ''))
        record.assert_called_once()
        self.assertIsNone(lifecycle_lock.read_record(lock))
        self.assertEqual(self.stops(), [])

    def test_ctrl_c_during_manager_launch_reports_possible_send(self):
        start = Mock(side_effect=KeyboardInterrupt)
        self.assertEqual(self.run_act('start', manager_start=start), (
            130, "Cancelled, but the request may already have been sent.\n"
                 "adt engine status shows the engine's state.\n", ''))
        start.assert_called_once_with(store_layout.read_store_id(self.root))
        self.assertEqual(self.stops(), [])

    def test_store_target_reports_torn_identity_read(self):
        with patch.object(store_layout, 'read_store_id', side_effect=sqlite3.DatabaseError):
            code, out, err = self.run_act('stop')
        self.assertEqual((code, err), (1, ''))
        self.assertEqual(out, f'The engine store at {os.path.realpath(self.root)} could not be read '
                              '(DatabaseError). Run this command again.\n')

    def test_offline_unsafe_runtime_folder_names_first_path_and_remedy(self):
        home = self.root.parent / "other home's"
        home.mkdir(mode=0o700)
        runtime = home / '.adt'
        (runtime / 'run').mkdir(parents=True, mode=0o755)
        runtime.chmod(0o755)
        path = quote(str(runtime))
        expected = (f'The runtime folder {path} is not private to you. Make it private with: chmod 700 {path}\n'
                    'Then run this command again.\n')
        with patch.dict(os.environ, {'HOME': str(home), 'XDG_RUNTIME_DIR': ''}), self.confirm() as confirm:
            for act in ('stop', 'start'):
                with self.subTest(act=act):
                    self.assertEqual(self.run_act(act), (1, expected, ''))
        confirm.assert_not_called()
        self.assertEqual(self.stops(), [])

    def _check_other_ready_path_fault(self):
        for fault, cause in (
            (ValueError('invalid_runtime_home'), 'invalid_runtime_home'),
            (PermissionError(errno.EACCES, 'Permission denied'), 'EACCES'),
        ):
            expected = f'The runtime folder for this store cannot be used ({cause}). Run this command again.\n'
            with patch.object(lifecycle_paths, 'ready_file_path', side_effect=fault), self.confirm() as confirm:
                for act in ('stop', 'start'):
                    result = self.run_act(act)
                    self.assertNotIn('not private', result[1])
                    self.assertEqual(result, (1, expected, ''))
            confirm.assert_not_called()
        self.assertEqual(self.stops(), [])

    def test_offline_other_ready_path_fault_names_cause(self):
        self._check_other_ready_path_fault()

    def test_other_ready_path_fault_rejects_not_private_control(self):
        store_target = lifecycle_paths.store_target

        def mislabel(*args, **kwargs):
            try:
                return store_target(*args, **kwargs)
            except lifecycle_paths.RuntimeFolderUnavailable as error:
                raise lifecycle_paths.RuntimeFolderUnavailable('The runtime folder is not private to you.') from error

        with (patch.object(lifecycle_paths, 'store_target', mislabel),
              self.assertRaisesRegex(AssertionError, 'not private.*found')):
            self._check_other_ready_path_fault()

    def _check_non_folder_ready_fault(self, reason):
        fault, expected = _non_folder_ready_fault(reason, self.root)
        with fault, self.confirm() as confirm:
            for act in ('stop', 'start'):
                result = self.run_act(act)
                self.assertNotIn('runtime folder', result[1])
                self.assertEqual(result, (1, expected, ''))
        confirm.assert_not_called()
        self.assertEqual(self.stops(), [])

    def test_offline_invalid_store_id_reports_damaged_identity(self):
        self.root = self.root.rename(self.root.with_name("other store's name"))
        self._check_non_folder_ready_fault('invalid_store_id')

    def test_offline_unsupported_platform_reports_supported_systems(self):
        self._check_non_folder_ready_fault('unsupported_platform')

    def test_non_folder_ready_fault_rejects_runtime_folder_control(self):
        store_target = lifecycle_paths.store_target

        def mislabel(*args, **kwargs):
            try:
                return store_target(*args, **kwargs)
            except (lifecycle_paths.StoreUnreadable, ValueError) as error:
                raise lifecycle_paths.RuntimeFolderUnavailable(
                    'The runtime folder for this store cannot be used. Run this command again.',
                ) from error

        with patch.object(lifecycle_paths, 'store_target', mislabel):
            for reason in ('invalid_store_id', 'unsupported_platform'):
                with (self.subTest(reason=reason),
                      self.assertRaisesRegex(AssertionError, 'runtime folder.*found')):
                    self._check_non_folder_ready_fault(reason)

    def test_offline_confirmation_shows_one_act_line(self):
        prove = Mock(return_value=b'synthetic-signature')
        with (patch.object(lifecycle_cli, '_tty_prove', return_value=prove),
              patch.object(operator_terminal, '_verify_signature'),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            code = adt_cli.main(['engine', 'stop', '--store-root', str(self.root), '--project', 'alpha'],
                                lifecycle_hooks={'prove': prove})
        self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))
        line = f'Stop project alpha ({page.P}) in store {os.path.realpath(self.root)}'
        self.assertEqual(err.getvalue().splitlines(), [line])
        self.assertEqual(prove.call_count, 1)
        self.assertEqual(prove.call_args.args[1], line)
        self.assertEqual(self.stops(), [('project', page.P, 'project_stop|terminal')])

    def test_offline_other_engine_error_has_defined_refusal(self):
        root = os.path.realpath(self.root)
        fault = errors.error_for('E-NO-ROOT', directory=root)
        with patch.object(store_layout, 'read_store_id', side_effect=fault), self.confirm() as confirm:
            for act in ('stop', 'start'):
                with self.subTest(act=act):
                    self.assertEqual(self.run_act(act), (
                        1, f'The engine store at {root} could not be read (E-NO-ROOT). '
                           'Run this command again.\n', ''))
        confirm.assert_not_called()
        self.assertEqual(self.stops(), [])

    def test_stop_statement_is_one_text(self):
        expected = (
            "The engine now refuses every request from its agents, so none can send a relay, "
            "get an approval, or make a commit or merge that needs the engine's permission, "
            "until you start it again.",
            "Agents already running are not ended, and what they do without the engine still "
            "works, such as editing files, pushing to branches the kit does not protect, and "
            "opening pull requests.",
        )
        with self.confirm():
            code, out, err = self.run_act('stop', 'alpha')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(tuple(out.splitlines()[1:3]), expected)
        self.assertTrue(all(out.splitlines().count(line) == 1 for line in expected))

    def test_project_stop_words(self):
        with self.confirm():
            code, out, err = self.run_act('stop', 'alpha')
        self.assertEqual((code, err), (0, ''))
        lines = out.splitlines()
        self.assertEqual(lines[0], 'Project alpha is stopped.')
        self.assertEqual(lines[3:], [
            'The other projects in this store keep running.',
            f'To start it again: adt engine start --project alpha --store-root '
            f'{quote(os.path.realpath(self.root))}',
        ])

    def test_project_name_rule_excludes_ids(self):
        addresses.validate_name('project', 'a' + '9-' * 15 + 'z')
        for invalid in (page.P, 'a' * 33):
            with self.subTest(invalid=invalid), self.assertRaises(addresses.AddressRefused):
                addresses.validate_name('project', invalid)

    def test_lock_held_during_check(self):
        def confirm(*_args, **_kwargs):
            with self.assertRaises(store_cli.StoreBusy):
                with store_cli.held_store(self.root, 'adt engine start'):
                    self.fail('confirmation ran without store lock')
            record = lifecycle_lock.read_record(self.root / store_layout._INCUMBENT_LOCK)
            self.assertEqual((record.pid, record.holder), (os.getpid(), 'adt engine stop'))
            return operator_terminal.OperatorPrincipal('terminal')

        with patch.object(lifecycle_cli, '_confirm_local', side_effect=confirm):
            self.assertEqual(self.run_act('stop', 'alpha')[0], 0)
        self.assertIsNone(lifecycle_lock.read_record(self.root / store_layout._INCUMBENT_LOCK))

    def test_ctrl_c_at_password_writes_nothing(self):
        for act in ('stop', 'start'):
            with self.subTest(act=act):
                if act == 'start':
                    with self.confirm():
                        self.assertEqual(self.run_act('stop', 'alpha')[0], 0)
                before = self.stops()
                with (patch.object(lifecycle_cli, '_tty_prove', return_value=Mock(side_effect=KeyboardInterrupt)),
                      patch.object(api_writer, 'record_lifecycle_act') as write):
                    code, out, _err = self.run_act(act, 'alpha')
                past = 'stopped' if act == 'stop' else 'started'
                self.assertEqual((code, out), (130, f'Not {past}: you cancelled. Nothing changed.\n'))
                write.assert_not_called()
                self.assertEqual(self.stops(), before)

    def test_no_prove_without_tty(self):
        prove = Mock(side_effect=AssertionError('prompt requested without a tty'))
        argv = ['engine', 'stop', '--store-root', str(self.root), '--project', 'alpha']
        real_open = os.open

        def open_without_tty(path, *args, **kwargs):
            if path == '/dev/tty':
                raise OSError('no controlling tty')
            return real_open(path, *args, **kwargs)

        with (patch.object(lifecycle_cli.os, 'open', side_effect=open_without_tty),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            code = adt_cli.main(argv, lifecycle_hooks={'prove': prove})
        self.assertEqual(code, 1)
        self.assertIn('only be confirmed from a terminal', out.getvalue())
        self.assertEqual(err.getvalue(), '')
        self.assertEqual(self.stops(), [])
        prove.assert_not_called()

    def test_start_after_stop_requires_check(self):
        with self.confirm():
            self.assertEqual(self.run_act('stop', 'alpha')[0], 0)
        with patch.object(lifecycle_cli, '_confirm_local',
                          side_effect=operator_terminal.OperatorCheckRefused('prove_failed')) as confirm:
            code, out, _err = self.run_act('start', 'alpha')
        self.assertEqual(code, 1)
        self.assertIn('your password was not confirmed', out)
        self.assertEqual(confirm.call_args.args[:2], ('project_start', {'project_id': page.P}))
        self.assertEqual(self.stops(), [('project', page.P, 'project_stop|terminal')])

    def test_stop_beside_kill_takes_the_gap(self):
        hold = store_cli.held_store(self.root, 'engine')
        hold.__enter__()
        released = False
        stable = time.monotonic()

        def sleep(delay):
            nonlocal released
            self.assertAlmostEqual(delay, 0.25)
            self.assertFalse(released)
            hold.__exit__(None, None, None)
            released = True

        clock = SimpleNamespace(monotonic=lambda: stable, sleep=sleep)
        try:
            with (patch.object(lifecycle_cli, '_live_act', return_value=None),
                  patch.object(lifecycle_cli, 'time', clock), self.confirm()):
                self.assertEqual(self.run_act('stop', 'alpha')[0], 0)
        finally:
            if not released:
                hold.__exit__(None, None, None)
        self.assertTrue(released)
        self.assertEqual(self.stops(), [('project', page.P, 'project_stop|terminal')])

    def test_holder_record_lines(self):
        cases = (
            ('adt store restore', 'Check the restore job.', True),
            ('adt store abandon', 'Check the abandon job.', True),
            ('adt engine stop', None, True),
            ('engine', None, False),
            (None, None, False),
        )
        for holder, hint, calls_store in cases:
            with self.subTest(holder=holder):
                record = None if holder is None else lifecycle_lock.HolderRecord(os.getpid(), holder)
                clock = SimpleNamespace(monotonic=Mock(side_effect=(0.0, 60.0)), sleep=Mock())
                with (patch.object(store_cli, 'held_store', side_effect=store_cli.StoreBusy(record)),
                      patch.object(lifecycle_cli, 'time', clock),
                      patch.object(store_backup, 'kill_line', return_value=hint) as guide):
                    code, out, err = self.run_act('stop')
                self.assertEqual((code, err), (1, ''))
                if calls_store:
                    guide.assert_called_once_with(holder, os.getpid())
                    self.assertEqual(out.splitlines(), [
                        f'Not stopped: {holder} (process {os.getpid()}) has held the store for 60 seconds. '
                        'Nothing changed.', 'Run this command again when it has finished.',
                    ] + ([] if hint is None else [hint]))
                else:
                    guide.assert_not_called()
                    self.assertIn('Nothing changed.', out)

    def test_engine_down_act_through_store(self):
        for scope, project in (('project', 'alpha'), ('store', None)):
            with self.subTest(scope=scope):
                calls = []
                original = api_writer.record_lifecycle_act

                def record(root, **kwargs):
                    with self.assertRaises(store_cli.StoreBusy):
                        with store_cli.held_store(root, 'adt engine stop'):
                            self.fail('record made without store lock')
                    calls.append((kwargs['act'], kwargs['scope'], kwargs['project_id'], kwargs['by']))
                    return original(root, **kwargs)

                layout = Mock(wraps=store_layout)
                layout.open_catalogue.side_effect = AssertionError('CLI opened raw catalogue')
                with (self.confirm(), patch.object(api_writer, 'record_lifecycle_act', side_effect=record),
                      patch.object(lifecycle_cli, 'store_layout', layout)):
                    self.assertEqual(self.run_act('stop', project)[0], 0)
                    self.assertEqual(self.run_act('start', project, manager_start=lambda _: True)[0],
                                     int(project is not None))
                project_id = None if project is None else page.P
                prefix = 'engine' if project is None else 'project'
                self.assertEqual(calls, [
                    ('stop', scope, project_id, f'{prefix}_stop|terminal'),
                    ('start', scope, project_id, f'{prefix}_start|terminal'),
                ])
                self.assertEqual(self.stops(), [])

    def test_engine_down_act_answers(self):
        for answer, status, line in (
            ('stopped', 0, 'Project alpha is stopped.'),
            ('already_stopped', 1, 'Project alpha is already stopped.'),
            ('not_recorded', 1, 'Not stopped: the engine could not record the stop. Nothing changed.'),
            ('not_known', 75, 'The stop was sent, but the engine could not yet confirm that it was recorded.'),
        ):
            with self.subTest(answer=answer), self.confirm(), patch.object(
                    api_writer, 'record_lifecycle_act', return_value=answer):
                code, out, err = self.run_act('stop', 'alpha')
                self.assertEqual((code, err, out.splitlines()[0]), (status, '', line))
                if answer == 'not_known':
                    self.assertNotIn('not recorded', out)

        with (closing(store_layout.open_catalogue(self.root)) as db, db):
            store_layout.record_stop(db, 'store', None, 'engine_stop|page')
        for answer, status, starts in (('started', 0, True), ('not_stopped', 1, True),
                                       ('not_known', 75, False), ('still_stopped', 1, False)):
            with self.subTest(answer=answer), self.confirm(), patch.object(
                    api_writer, 'record_lifecycle_act', return_value=answer):
                manager = Mock(return_value=True)
                self.assertEqual(self.run_act('start', manager_start=manager)[0], status)
                self.assertEqual(manager.call_count, int(starts))

    def test_stop_file_removal_does_not_start(self):
        import shutil

        with self.confirm():
            self.assertEqual(self.run_act('stop', 'alpha')[0], 0)
            self.assertEqual(self.run_act('stop')[0], 0)
        run = self.root / 'run'
        if run.exists():
            for entry in run.iterdir():
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
        with redirect_stdout(io.StringIO()) as status:
            self.assertEqual(adt_cli.main(['engine', 'status', '--json', '--store-root', str(self.root)]), 0)
        value = json.loads(status.getvalue())
        self.assertEqual(value['state'], 'stopped')
        self.assertEqual(value['projects'], [])
        self.assertCountEqual(self.stops(), [
            ('project', page.P, 'project_stop|terminal'), ('store', None, 'engine_stop|terminal'),
        ])

    def test_guard_precedes_each_no_service_act(self):
        with (patch.object(store_backup, 'unfinished_restore',
                           return_value=store_backup.UnfinishedRestore('restore-job', '/saved/backup')) as guard,
              patch.object(store_layout, 'read_store_id', side_effect=AssertionError('read identity')) as read,
              patch.object(store_layout, 'open_catalogue_readonly',
                           side_effect=AssertionError('read catalogue')) as catalogue,
              patch.object(api_writer, 'record_lifecycle_act',
                           side_effect=AssertionError('wrote stop')) as write, self.confirm() as confirm):
            for act in ('start', 'stop'):
                for project in (None, 'alpha'):
                    with self.subTest(act=act, project=project):
                        code, out, err = self.run_act(act, project)
                        self.assertEqual((code, err), (1, ''))
                        self.assertIn('from /saved/backup (job restore-job) stopped', out)
            self.assertEqual(guard.call_count, 4)
        for operation in (read, catalogue, write, confirm):
            operation.assert_not_called()

    def check_offline_snapshot_unsettled(self, outcome):
        child = """
import sys
from relay_engine import adt_cli, api_writer

original = api_writer.StoreWriter.settle_private_io
def settle(writer, deadline):
    if not original(writer, deadline):
        raise AssertionError('fixture writer did not close')
    if sys.argv[2] == 'raise':
        raise OSError('injected settle failure')
    return False

api_writer.StoreWriter.settle_private_io = settle
raise SystemExit(adt_cli.main(['engine', 'stop', '--store-root', sys.argv[1], '--project', 'alpha']))
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]))
        result = subprocess.run([sys.executable, '-B', '-c', child, str(self.root), outcome],
                                capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(result.returncode, 75, result)
        self.assertIn("could not confirm the store's files are closed", result.stdout)
        self.assertEqual(result.stderr, '')
        self.assertEqual(self.stops(), [])

    def test_offline_snapshot_false_settle_prints_line_and_exits_75(self):
        self.check_offline_snapshot_unsettled('false')

    def test_offline_snapshot_raised_settle_prints_line_and_exits_75(self):
        self.check_offline_snapshot_unsettled('raise')

    def test_engine_act_exit_75_prints_own_line(self):
        child = """
import sys
import threading
from relay_engine import adt_cli, api_writer, lifecycle_cli, operator_terminal

original = api_writer.StoreWriter._close_files
def close_files(writer):
    # The catalogue inspection retires normally. Only the mutation's writer
    # is parked while the real S21 hard-exit path renders its answer.
    if getattr(writer, '_test_park_retirement', False):
        threading.Event().wait()
    return original(writer)
api_writer.StoreWriter._close_files = close_files
submit = api_writer.StoreWriter.submit_declared
def submit_declared(writer, *args, **kwargs):
    answer = submit(writer, *args, **kwargs)
    writer._test_park_retirement = True
    return answer
api_writer.StoreWriter.submit_declared = submit_declared
lifecycle_cli._confirm_local = lambda *args, **kw: operator_terminal.OperatorPrincipal('terminal')
raise SystemExit(adt_cli.main(['engine', 'stop', '--store-root', sys.argv[1], '--project', 'alpha']))
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]))
        result = subprocess.run([sys.executable, '-B', '-c', child, str(self.root)],
                                capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(result.returncode, 75, result)
        self.assertEqual(result.stdout.splitlines()[0], 'Project alpha is stopped.')
        self.assertIn(f'To start it again: adt engine start --project alpha --store-root '
                      f'{quote(os.path.realpath(self.root))}\n', result.stdout)
        self.assertEqual(result.stderr, '')
        self.assertEqual(self.stops(), [('project', page.P, 'project_stop|terminal')])

    def test_start_manager_failure_reports_cold_isolated_store(self):
        with self.confirm():
            self.assertEqual(self.run_act('stop')[0], 0)
            start = Mock(return_value=False)
            code, out, err = self.run_act('start', manager_start=start)
        self.assertEqual((code, err), (1, ''))
        self.assertEqual(out.splitlines(), [
            'The engine is started.',
            'The engine is not running.',
            "This alpha has no command that starts an engine for a store outside your home's .adt folder.",
        ])
        self.assertEqual(self.stops(), [])
        start.assert_called_once_with(store_layout.read_store_id(self.root))

    def test_store_start_calls_manager_only_after_release(self):
        from relay_engine import lifecycle_lock

        expected_store_id = store_layout.read_store_id(self.root)
        starts = []

        def start_manager(store_id):
            with store_cli.held_store(self.root, 'adt engine start'):
                self.assertEqual(self.stops(), [])
            starts.append(store_id)
            return True

        with self.confirm() as confirm:
            self.assertEqual(self.run_act('stop'), (0, 'The engine is stopped.\n', ''))
            self.assertEqual(self.stops(), [('store', None, 'engine_stop|terminal')])
            self.assertEqual(self.run_act('start', manager_start=start_manager), (0, 'The engine is started.\n', ''))
            self.assertEqual(self.run_act('start', manager_start=start_manager), (0, '', ''))
            self.assertEqual([call.args[0] for call in confirm.call_args_list],
                             ['engine_stop', 'engine_start'])
        self.assertEqual(starts, [expected_store_id, expected_store_id])
        lock = self.root / store_layout._INCUMBENT_LOCK
        self.assertIsNone(lifecycle_lock.read_record(lock))


class LifecycleLiveActTests(unittest.TestCase):
    setUp = page.LifecyclePageTests.setUp
    stops = LifecycleActTests.stops
    start = page.LifecyclePageTests.start

    def run_live_act(self, act, confirm, prove):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = adt_cli.main(['engine', act, '--store-root', str(self.root), '--project', 'alpha'],
                                lifecycle_hooks={'prove': prove, 'confirm_live': confirm})
        return code, out.getvalue(), err.getvalue()

    def test_live_unsafe_runtime_folder_has_defined_refusal(self):
        self.start()
        runtime = Path(os.environ['HOME']) / '.adt'
        runtime.mkdir(mode=0o755, exist_ok=True)
        with patch.dict(os.environ, {'XDG_RUNTIME_DIR': ''}):
            runtime.chmod(0o755)
            path = quote(str(runtime))
            expected = (f'The runtime folder {path} is not private to you. Make it private with: chmod 700 {path}\n'
                        'Then run this command again.\n')
            confirm = Mock(side_effect=AssertionError('asked for proof'))
            for act in ('stop', 'start'):
                with self.subTest(act=act):
                    clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 0, 61]), sleep=Mock())
                    with patch.object(lifecycle_cli, 'time', clock):
                        self.assertEqual(self.run_live_act(act, confirm, None), (1, expected, ''))
        confirm.assert_not_called()
        self.assertEqual(self.stops(), [])

    def test_live_non_folder_ready_faults_have_defined_refusals(self):
        self.start()
        confirm = Mock(side_effect=AssertionError('asked for proof'))
        for reason in ('invalid_store_id', 'unsupported_platform'):
            fault, expected = _non_folder_ready_fault(reason, self.root)
            with fault:
                for act in ('stop', 'start'):
                    with self.subTest(reason=reason, act=act):
                        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 0, 61]), sleep=Mock())
                        with patch.object(lifecycle_cli, 'time', clock):
                            self.assertEqual(self.run_live_act(act, confirm, None), (1, expected, ''))
        confirm.assert_not_called()
        self.assertEqual(self.stops(), [])

    def test_unknown_project_refuses_without_waiting_for_silent_holder(self):
        self.start()
        # Keep the real Store writer and catalogue open, but make discovery
        # appear silent. The name must be refused without trying discovery.
        with patch.object(lifecycle_cli, '_live_act',
                          side_effect=AssertionError('polled before resolving the project')) as poll:
            code, out, err = self.run_unknown_project()
        self.assertEqual((code, err), (1, ''))
        self.assertIn(f'No project named absent in store {os.path.realpath(self.root)}. Nothing changed.', out)
        self.assertNotIn('Waiting for the engine', out)
        poll.assert_not_called()

    def run_unknown_project(self):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = adt_cli.main(['engine', 'stop', '--store-root', str(self.root), '--project', 'absent'])
        return code, out.getvalue(), err.getvalue()

    def test_live_project_start_when_served_never_asks_for_password(self):
        self.start()
        confirm = Mock(return_value={'result': 'not_stopped'})
        prove = Mock()
        with patch.object(lifecycle_cli, '_tty_prove', return_value=prove) as tty:
            result = self.run_live_act('start', confirm, prove)
        self.assertEqual(result, (1, 'Project alpha is not stopped. Nothing changed.\n', ''))
        tty.assert_not_called()
        confirm.assert_not_called()
        prove.assert_not_called()
        self.assertEqual(self.stops(), [])

    def test_live_pre_record_terminal_refusals_are_not_uncertain(self):
        self.start()
        for code, cls, kind, remedy in (
            ('E_TERMINAL_CHALLENGE', 'conflict', 'challenge_expired', 'request_new_challenge'),
            ('E_TERMINAL_CHECK', 'auth', 'bad_signature', 'confirm_again'),
            ('E_TERMINAL_INVALID', 'wire', 'purpose_unhandled', 'update_kit'),
        ):
            with self.subTest(code=code):
                def confirm(*args, **kwargs):
                    return api_client.ApiErrorValue(code, cls, {'kind': kind}, remedy)

                status, out, err = self.run_live_act('stop', confirm, None)
                self.assertEqual((status, err), (1, ''), out)
                self.assertIn('Nothing changed.', out)
                self.assertNotIn('was sent', out)
        self.assertEqual(self.stops(), [])

    def test_live_refusal_reports_its_own_line(self):
        self.start()
        confirm = Mock(return_value=api_client.ApiErrorValue(
            'E_API_INTERNAL', 'internal', {'kind': 'internal'}, ''))
        status, out, err = self.run_live_act('stop', confirm, None)
        self.assertEqual((status, out, err), (1, 'E_API_INTERNAL internal\n', ''))
        self.assertEqual(self.stops(), [])

    def test_live_not_sent_uses_its_line_or_cancelled(self):
        self.start()
        for line, expected, status in (
            ('The engine refused the challenge.', 'The engine refused the challenge.\n', 1),
            (None, 'Not stopped: you cancelled. Nothing changed.\n', 130),
        ):
            with self.subTest(line=line):
                confirm = Mock(side_effect=operator_terminal.ActNotSent(line))
                self.assertEqual(self.run_live_act('stop', confirm, None), (status, expected, ''))
        self.assertEqual(self.stops(), [])

    def test_ctrl_c_after_live_proof_reports_possible_send(self):
        self.start()
        proof = Mock(return_value=b'synthetic-signature')

        def confirm(_client, _purpose, _args, *, act_line, prove, typed_refusals):
            self.assertTrue(typed_refusals)
            self.assertEqual(prove(b'message', act_line), b'synthetic-signature')
            raise KeyboardInterrupt

        with patch.object(lifecycle_cli, '_tty_prove', return_value=proof):
            try:
                result = self.run_live_act('stop', confirm, proof)
            except KeyboardInterrupt:
                self.fail("CLI did not render cancellation after possible send")
            self.assertEqual(result, (
                130, "Cancelled, but the request may already have been sent.\n"
                     "adt engine status shows the project's state.\n", ''))
        proof.assert_called_once()
        self.assertEqual(self.stops(), [])

    def test_live_answer_lost_uses_its_line_and_status_hint(self):
        self.start()
        for project, state_of in (('alpha', 'the project'), (None, 'the engine')):
            with self.subTest(project=project):
                args = ['engine', 'stop', '--store-root', str(self.root)]
                if project is not None:
                    args += ['--project', project]
                confirm = Mock(side_effect=operator_terminal.ActAnswerLost('The connection closed.'))
                with redirect_stdout(io.StringIO()) as out:
                    code = adt_cli.main(args, lifecycle_hooks={'confirm_live': confirm})
                self.assertEqual(code, 75)
                self.assertEqual(out.getvalue(),
                                 f"The connection closed.\nadt engine status shows {state_of}'s state.\n")

    def test_ctrl_c_in_loop_writes_nothing(self):
        self.start()
        original_snapshot = lifecycle_cli._snapshot
        original_print = lifecycle_cli._act_lines
        for act in ('stop', 'start'):
            for boundary in ('sleep', 'snapshot', 'print'):
                with self.subTest(act=act, boundary=boundary), ExitStack() as guards:
                    confirm = Mock(side_effect=AssertionError('asked for proof'))
                    if boundary == 'snapshot':
                        # Pass the busy-holder lookup, then interrupt the live snapshot.
                        guards.enter_context(patch.object(lifecycle_cli, '_snapshot', side_effect=(
                            original_snapshot(os.path.realpath(self.root), 'alpha'), KeyboardInterrupt,
                        )))
                    elif boundary == 'sleep':
                        sleep = Mock(side_effect=KeyboardInterrupt)
                        clock = SimpleNamespace(monotonic=Mock(side_effect=[0.0, 1.0, 1.0]), sleep=sleep)
                        guards.enter_context(patch.object(lifecycle_cli, '_live_act', return_value=None))
                        guards.enter_context(patch.object(lifecycle_cli, 'time', clock))
                    else:
                        guards.enter_context(patch.object(lifecycle_cli, '_snapshot', return_value=(None, (), None, None)))

                        def output(*lines):
                            if lines[0].startswith('No project named'):
                                raise KeyboardInterrupt
                            original_print(*lines)

                        guards.enter_context(patch.object(lifecycle_cli, '_act_lines', side_effect=output))
                    try:
                        result = self.run_live_act(act, confirm, None)
                    except KeyboardInterrupt:
                        self.fail('CLI did not render cancellation')
                    past = 'stopped' if act == 'stop' else 'started'
                    self.assertEqual((result[0], result[1].splitlines()[-1], result[2]),
                                     (130, f'Not {past}: you cancelled. Nothing changed.', ''))
                    confirm.assert_not_called()
                    self.assertEqual(self.stops(), [])

    def test_live_refusal_without_kind_keeps_its_code(self):
        self.start()
        confirm = Mock(return_value=api_client.ApiErrorValue('E_API_INTERNAL', 'internal', {}, ''))
        self.assertEqual(self.run_live_act('stop', confirm, None), (1, 'E_API_INTERNAL\n', ''))
        self.assertEqual(self.stops(), [])

    def test_already_stopped_project_refuses_before_wait_or_discovery(self):
        self.start()
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            store_layout.record_stop(db, 'project', page.P, 'project_stop|page')
        with patch.object(lifecycle_cli, '_live_act', return_value=75) as poll:
            result = self.run_live_act('stop', Mock(), None)
        self.assertEqual(result[0], 1)
        self.assertIn('Project alpha is already stopped', result[1])
        poll.assert_not_called()

    def test_unknown_project_lists_active_routes_in_store_order(self):
        self.start()
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            db.execute("UPDATE project_routes SET name='Gamma' WHERE project_id=?", (page.P,)).close()
            store_layout.reserve_project(db, page.Q, 'alpha', 2)
            other = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
            store_layout.reserve_project(db, other, 'beta', 3)
            store_layout.activate_project(db, other)
            store_layout.record_stop(db, 'project', other, 'project_stop|page')
        code, out, err = self.run_unknown_project()
        self.assertEqual((code, err), (1, ''))
        self.assertEqual(out.splitlines()[-1], 'Projects in this store: Gamma, beta')

    def test_stop_failure_removes_supervisor_before_replacement(self):
        self.start()
        store_id = store_layout.read_store_id(self.root)
        view = supervision.view_for(store_id)
        self.assertIsNotNone(view)
        with (patch.object(self.service._bridge, 'stop', return_value=False),
              self.assertRaisesRegex(OSError, 'operator transport retirement incomplete')):
            self.service.stop()
        self.assertIsNone(supervision.view_for(store_id))
        self.assertFalse(view._watchdog_thread.is_alive())

        # Retire the old Store owner normally before a replacement takes its receipt.
        self.service.stop()
        receipt = self.service._retired_admission
        replacement = api_service.ApiService(str(self.root), clock=lambda: next(self.tick),
                                             bridge_port=0, notifier_mode='off', admission=receipt)
        self.addCleanup(replacement.stop)
        self.assertIsNotNone(replacement.start())
        self.assertIsNotNone(supervision.view_for(store_id))

    def test_engine_status_includes_worker_before_first_pass(self):
        from relay_engine import lifecycle_state

        def build(_context):
            return supervision.RowOutput((supervision.WorkerSpec(
                'engine_liveness', 'platform', 60, False,
                lambda _now: self.fail('worker unexpectedly ran before its first tick')),))

        with patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': build}):
            self.start()
        observed = []
        serialize = lifecycle_state.state_json

        def capture(state):
            observed.extend(state.workers)
            return serialize(state)

        with (patch.object(lifecycle_state, 'state_json', capture),
              closing(service.Connection(self.ready.socket)) as conn):
            answer = conn.call('engine.status', {})
        self.assertEqual(set(answer['result']), set(KEYS))
        self.assertEqual([(worker['name'], worker['started']) for worker in observed],
                         [('engine_liveness', False)])

    def test_project_stop_service_answers(self):
        self.start()
        for answer, code, line in (
            ('stopped', 0, 'Project alpha is stopped.'),
            ('already_stopped', 1, 'Project alpha is already stopped.'),
            ('not_recorded', 1, 'Not stopped: the engine could not record the stop. Nothing changed.'),
            ('not_known', 75, 'The stop was sent, but the engine could not yet confirm that it was recorded.'),
        ):
            with self.subTest(answer=answer):
                status, out, err = self.run_live_act('stop', Mock(return_value={'result': answer}), None)
                self.assertEqual((status, err, out.splitlines()[0]), (code, '', line))
                if answer in ('stopped', 'already_stopped'):
                    prefix = 'To start it again' if answer == 'stopped' else 'Start it with'
                    self.assertEqual(out.splitlines()[-1],
                                     f'{prefix}: adt engine start --project alpha --store-root '
                                     f'{quote(os.path.realpath(self.root))}')
                if answer == 'not_known':
                    self.assertNotIn('not recorded', out)
                    self.assertNotIn('running', out)

    def test_project_start_service_answers(self):
        self.start()
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            store_layout.record_stop(db, 'project', page.P, 'project_stop|page')
        for answer, code, line in (
            ('started', 0, 'Project alpha is started.'),
            ('not_stopped', 1, 'Project alpha is not stopped. Nothing changed.'),
            ('started_not_served', 1, 'Project alpha is started, but the engine could not confirm '
                                    'its start notice, so it is not served yet.'),
            ('still_stopped', 1, 'Not started: project alpha is still stopped. Nothing changed.'),
            ('not_known', 75, 'The start was sent, but the engine could not yet confirm that it was recorded.'),
        ):
            with self.subTest(answer=answer):
                status, out, err = self.run_live_act('start', Mock(return_value={'result': answer}), None)
                self.assertEqual((status, err, out.splitlines()[0]), (code, '', line))

    def _stop_and_start_items_order_notices(self):
        import runpy

        other, _key = service.ApiServiceTests._second_routed_project(self)
        self.start()
        service.wait_for_served(self.service, other)
        tools = Path(__file__).resolve().parents[2]
        confirm = runpy.run_path(str(tools / 'adt'))['confirm_with_service']

        def prove(_message, _line):
            return b'synthetic-signature'

        with (patch.object(lifecycle_cli, '_tty_prove', return_value=prove),
              patch.object(operator_terminal, '_verify_signature')):
            for act, project in (('stop', 'alpha'), ('stop', 'z-second'), ('start', 'alpha')):
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    code = adt_cli.main(
                        ['engine', act, '--store-root', str(self.root), '--project', project],
                        lifecycle_hooks={'prove': prove, 'confirm_live': confirm})
                self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))

        def notices(conn):
            with closing(conn.execute(
                "SELECT subkind, project_id FROM queue_items "
                "WHERE subkind IN ('project_stopped','project_started') ORDER BY raised_position"
            )) as cursor:
                return cursor.fetchall()

        return self.service.writer.read_catalogue(notices), other

    def test_stop_and_start_items_order(self):
        notices, other = self._stop_and_start_items_order_notices()
        self.assertEqual(notices, [
            ('project_stopped', page.P), ('project_stopped', other), ('project_started', page.P),
        ])

    def test_stop_and_start_items_order_high_water_control(self):
        read_events = store_layout.stop_events_after

        def row_high_water(conn, position):
            events = []
            for event in read_events(conn, 0):
                if event.row_id > position:
                    position = event.row_id
                    events.append(replace(event, event_id=position))
            return events

        with patch.object(store_layout, 'stop_events_after', row_high_water):
            notices, other = self._stop_and_start_items_order_notices()
        self.assertNotIn(('project_started', page.P), notices)
        self.assertEqual(notices, [('project_stopped', page.P), ('project_stopped', other)])

    def test_service_up_through_confirm_with_service(self):
        import runpy
        from relay_engine import operator_terminal

        self.start()
        tools = Path(__file__).resolve().parents[2]
        confirm_live = runpy.run_path(str(tools / 'adt'))['confirm_with_service']
        signed = []

        def prove(message, line):
            signed.append((message, line))
            return b'synthetic-signature'

        with (patch.object(lifecycle_cli, '_tty_prove', return_value=prove),
              patch.object(operator_terminal, '_verify_signature') as verify,
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            code = adt_cli.main(['engine', 'stop', '--store-root', str(self.root), '--project', 'alpha'],
                                lifecycle_hooks={'prove': prove, 'confirm_live': confirm_live})
        self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))
        self.assertEqual(out.getvalue().splitlines()[0], 'Project alpha is stopped.')
        message, line = signed[0]
        self.assertIn(f'Stop project alpha ({page.P}) in store {os.path.realpath(self.root)}', line)
        self.assertIn(b'\x00project_stop\x00', message)
        self.assertEqual(verify.call_args.args[:2], (message, b'synthetic-signature'))
        self.assertEqual(self.stops(), [('project', page.P, 'project_stop|terminal')])

    def test_service_helper_refusals_and_transport_loss(self):
        import runpy
        from functools import partial

        self.start()
        helper = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))['confirm_with_service']
        original = api_client.ApiClient.call
        challenge = 'operator.terminal-challenge'
        act = 'operator.terminal-act'
        for case, expected, order in (
            ('refused challenge', (1, 'E_TERMINAL_CHALLENGE challenge_expired\n', ''), [challenge]),
            ('not sent', (1, 'not_performed\n', ''), [challenge]),
            ('lost answer', (75, "unknown\nadt engine status shows the project's state.\n", ''),
             [challenge, 'show', 'prove', act]),
        ):
            with self.subTest(case=case):
                trace = []

                def call(client, op, args):
                    trace.append(op)
                    if op == challenge and case == 'refused challenge':
                        return api_client.ApiErrorValue('E_TERMINAL_CHALLENGE', 'conflict',
                                                        {'kind': 'challenge_expired'}, 'request_new_challenge')
                    if op == challenge and case == 'not sent':
                        raise api_client.EndpointUnavailable('not_performed')
                    if op == act:
                        self.assertEqual(args['purpose'], 'project_stop')
                        raise api_client.EndpointUnavailable('unknown')
                    return original(client, op, args)

                def prove(_message, _line):
                    trace.append('prove')
                    return b'synthetic-signature'

                def show(line):
                    trace.append('show')
                    self.assertIn(f'Stop project alpha ({page.P}) in store ', line)

                with (patch.object(lifecycle_cli, '_tty_prove', return_value=prove),
                      patch.object(api_client.ApiClient, 'call', call)):
                    result = self.run_live_act('stop', partial(helper, show=show), prove)
                self.assertEqual(result, expected)
                self.assertEqual(trace, order)
                self.assertEqual(self.stops(), [])

    def test_service_helper_rejects_duplicate_line_and_false_no_change_controls(self):
        import runpy
        from functools import partial

        self.start()
        helper = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))['confirm_with_service']
        original = api_client.ApiClient.call
        line = f'Stop project alpha ({page.P}) in store {os.path.realpath(self.root)}'
        expected = (75, "unknown\nadt engine status shows the project's state.\n", line + '\n')

        def call(client, op, args):
            if op == 'operator.terminal-act':
                raise api_client.EndpointUnavailable('unknown')
            return original(client, op, args)

        def show(text):
            print(text, file=sys.stderr)

        checked = partial(helper, show=show)

        def output_early(client, purpose, args, *, act_line, **kwargs):
            show(act_line)
            return checked(client, purpose, args, act_line=act_line, **kwargs)

        def false_no_change(*args, **kwargs):
            try:
                return checked(*args, **kwargs)
            except operator_terminal.ActAnswerLost as error:
                raise operator_terminal.ActAnswerLost('Nothing changed.') from error

        proof = Mock(return_value=b'synthetic-signature')
        with (patch.object(lifecycle_cli, '_tty_prove', return_value=proof),
              patch.object(api_client.ApiClient, 'call', call)):
            self.assertEqual(self.run_live_act('stop', checked, proof), expected)
            for confirm, bad_result in (
                (output_early, (75, expected[1], (line + '\n') * 2)),
                (false_no_change, (75, expected[1].replace('unknown', 'Nothing changed.'), expected[2])),
            ):
                with self.subTest(confirm=confirm.__name__):
                    result = self.run_live_act('stop', confirm, proof)
                    self.assertEqual(result, bad_result)
                    with self.assertRaises(AssertionError):
                        self.assertEqual(result, expected)
        self.assertEqual(self.stops(), [])


class LifecycleTransferReplayTests(unittest.TestCase):
    """A failure or a timeout here carries the serve's diagnostic records, read before cleanup."""

    @staticmethod
    def serve_records(root):
        text = ''
        for name in ('serve-diagnostics.log.1', 'serve-diagnostics.log'):
            try:
                kept = (Path(root) / name).read_text(errors='replace')
            except OSError:
                continue
            text += f'\n{name}:\n{kept}'
        return text

    @contextmanager
    def records_kept(self, root):
        """Entered after the scratch folder and before every serve, so it exits after each reap."""
        try:
            yield
        except (AssertionError, subprocess.TimeoutExpired) as error:
            raise self.failureException(f'{error}{self.serve_records(root)}') from error

    def test_engine_project_stop_then_transfer_across_restart(self):
        import itertools
        import runpy
        import select
        from contextlib import ExitStack

        from relay_engine import held_relays
        from relay_engine.tests.test_submit import draft

        bytecode = bytecode_state(Path(__file__).resolve().parents[2])
        # The check is for the children's writes; this process writes none until the cleanup restores it.
        self.enterContext(patch.object(sys, 'dont_write_bytecode', True))
        with ExitStack() as lifetime:
            temporary = lifetime.enter_context(tempfile.TemporaryDirectory(prefix='lc-x-', dir='/tmp'))
            scratch = Path(temporary).resolve()
            home, temporary = scratch / 'home', scratch / 'tmp'
            home.mkdir(mode=0o700)
            temporary.mkdir(mode=0o700)
            root, key = scratch / 'store', scratch / 'sender.key'
            lifetime.enter_context(self.records_kept(root))
            tools = Path(__file__).resolve().parents[2]
            adt = tools / 'adt'
            env = {k: v for k, v in os.environ.items() if not k.startswith(('ADT_', 'PYTHON'))}
            # The serve's own children, its notifier custodian among them, inherit this environment.
            env.update(HOME=str(home), TMPDIR=str(temporary), PYTHONPATH=str(tools),
                       PYTHONDONTWRITEBYTECODE='1')
            if 'XDG_RUNTIME_DIR' in env:
                xdg_runtime = scratch / 'xdg'
                xdg_runtime.mkdir(mode=0o700)
                env['XDG_RUNTIME_DIR'] = str(xdg_runtime)
            lifetime.enter_context(patch.dict(os.environ, env, clear=True))
            lifetime.enter_context(patch.object(tempfile, 'tempdir', str(temporary)))
            receiver = page.Q
            keys, ticks = {}, itertools.count(10000)

            def seed(path):
                service.seed_service_store(path, keys, ticks)
                with closing(store_layout.open_ledger(path, receiver, create=True)) as db, db:
                    db.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,1)',
                               (receiver, 'receiver')).close()
                    db.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by) "
                               "VALUES ('remote-team',?,'remote','pair',1,'operator')", (receiver,)).close()
                    db.execute("INSERT INTO seats(id,team_instance_id,role,state) "
                               "VALUES ('remote-seat','remote-team','implementer','occupied')").close()
                store_layout.ledger_path(path, receiver).chmod(0o600)
                with closing(store_layout.open_ledger(path, service.P)) as db, db:
                    db.execute('INSERT INTO cross_project_allows(receiver_project_id,revision,granted_at,granted_by) '
                               "VALUES (?,1,1,'operator')", (receiver,)).close()
                with closing(store_layout.open_catalogue(path)) as db, db:
                    store_layout.reserve_project(db, receiver, 'receiver', next(ticks))
                    store_layout.activate_project(db, receiver)

            admission = service.admitted_store_fixture(root, service.P, project_name='sender', seed=seed)
            auth = keys['planner']
            key.write_text(f"adt-seat-key-v1 {auth['key_id']} {auth['key_secret']}\n")
            key.chmod(0o600)

            # This seam replaces the installed password signer's privilege and key,
            # not the wire challenge, Store handler, foreground engine or CLI.
            server_bootstrap = """
import runpy
import sys
from relay_engine import operator_terminal
def verify(message, signature, **kwargs):
    if signature != b'test-signature':
        raise operator_terminal.OperatorCheckRefused('bad_signature')
operator_terminal._verify_signature = verify
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
            confirm_live = runpy.run_path(str(adt))['confirm_with_service']

            def prove(message, line):
                return b'test-signature'

            def boot(receipt):
                reader, writer = os.pipe()
                lifetime.callback(os.close, reader)
                try:
                    with service.private_idle(receipt, env) as (idle, child_env):
                        process = subprocess.Popen(
                            [sys.executable, '-B', '-c', server_bootstrap, str(adt), 'engine', 'serve',
                             # An ephemeral bridge port keeps restart independent of occupied ports.
                             '--store-root', str(root), '--seal-root', str(root.with_name(root.name + '-seal')),
                             '--bridge-port', '0'],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=dict(child_env, ADT_PRIVATE_RETIREMENT_FD=str(writer)),
                            pass_fds=(idle, writer))
                finally:
                    os.close(writer)

                def reap():
                    if process.poll() is None:
                        process.terminate()
                    try:
                        process.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate(timeout=5)

                lifetime.callback(reap)
                self.assertTrue(select.select([process.stdout], [], [], 15)[0], 'Engine readiness timed out')
                ready = os.fsdecode(process.stdout.readline()).strip()
                self.assertTrue(ready, f'Engine quit before publishing ready: {process.poll()}')
                return process, reader, ready

            def command(*args):
                done = subprocess.run([sys.executable, '-B', str(adt), *args], env=env, capture_output=True,
                                      text=True, timeout=15)
                self.assertEqual(done.returncode, 0, done.stderr)
                return json.loads(done.stdout)

            def terminal(act, project=None, *, manager_start=None):
                argv = ['engine', act, '--store-root', str(root)]
                if project is not None:
                    argv += ['--project', project]
                with (patch.object(lifecycle_cli, '_tty_prove', return_value=prove),
                      redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
                    code = adt_cli.main(argv, lifecycle_hooks={
                        'prove': prove, 'confirm_live': confirm_live, 'manager_start': manager_start,
                    })
                self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))

            def submit_once(ready, ordinal):
                sign = command('sign-in', '--host', 'codex', '--host-session-id', 'row60-sender',
                               '--operation-key', f'row60-sign-{ordinal}', '--key', str(key), '--ready', ready)
                path = scratch / f'draft-{ordinal}.md'
                path.write_bytes(draft(to='remote.implementer@receiver', subject=f'Row 60 transfer {ordinal}'))
                admitted = command('submit', str(path), '--submission-key', f'row60-transfer-{ordinal}',
                                   '--session-id', sign['session_id'], '--key', str(key), '--ready', ready)
                with closing(store_layout.open_ledger_readonly(root, service.P)) as ledger:
                    rows = held_relays.status(ledger, admitted['relay_id'])
                self.assertEqual([(row.receiver_project_id, row.state, row.reason) for row in rows],
                                 [(receiver, 'allowed', 'receiver_stopped')])
                return admitted['relay_id']

            def state_of():
                code = command('engine', 'status', '--store-root', str(root), '--json')
                return {row['project_id']: row['state'] for row in code['projects']}

            def runtime_id(ready):
                endpoint = api_client.read_ready_file(ready)
                with closing(service.Connection(endpoint.socket)) as connection:
                    return connection.connected['result']['runtime_instance_id']

            first, retire, first_ready = boot(admission)
            canonical_ready = Path(lifecycle_paths.ready_file_path(
                store_layout.read_store_id(root), platform=sys.platform, environ=env, home=str(home)))
            self.assertEqual(Path(first_ready), canonical_ready)
            self.assertTrue(canonical_ready.is_file())
            first_run_id = runtime_id(first_ready)
            for project in (service.P, receiver):
                # A published listener can precede project join completion.
                for _ in range(50):
                    if state_of().get(project) == 'served':
                        break
                    time.sleep(0.1)
                else:
                    self.fail(f'project {project} did not become served')
            terminal('stop', 'receiver')
            self.assertEqual(state_of()[receiver], 'stopped')
            first_id = submit_once(first_ready, 1)
            terminal('stop')
            _, error = first.communicate(timeout=15)
            self.assertEqual(first.returncode, 0, error)
            idle, proof = store_layout._decode_idle_receipt(os.read(retire, 65536))

            restarted = []

            def manager(store_id):
                self.assertEqual(store_id, store_layout.read_store_id(root))
                restarted.append(boot(service.AdmissionFixture(idle, proof)))
                return True

            from relay_engine import operator_terminal
            with patch.object(operator_terminal, '_verify_signature'):
                terminal('start', manager_start=manager)
            _, _, second_ready = restarted[0]
            second_run_id = runtime_id(second_ready)
            self.assertNotEqual(first_run_id, second_run_id)
            self.assertEqual(state_of()[receiver], 'stopped')
            self.assertNotEqual(first_id, submit_once(second_ready, 2))
        written = bytecode_written(Path(__file__).resolve().parents[2], bytecode)
        self.assertEqual(written, [], bytecode_message(written))


class ServeStopInterruptTests(unittest.TestCase):
    """Task note r3: an engine stop that lands inside the queue pass's question ingest."""

    # P9's window: adt engine stop commits the durable Store stop through the
    # writer, and only after the reply does a thread publish the stop and
    # fence the writer. A queue pass that starts in that window holds its
    # catalogue job's cursor, as store_layout.route's PRAGMA database_list
    # cursor does, when the fence interrupts. The child bootstrap makes the
    # window exact: the first question ingest after the durable stop holds a
    # cursor open, and the reply's stop thread starts once that cursor is
    # open. The hold reads on as soon as the interrupt returns. Files in PROBE
    # carry each step back: armed, opened, interrupted, the fetch error's
    # name, whether the fence saw the job end before the stop's active
    # deadline, and the error that left serve_forever, if any. Past that
    # deadline the stop's own publish answers the job, and the base exits 0 too.
    CHILD = """
import os
from pathlib import Path
import runpy
import sys
import threading
import time
from relay_engine import api_service, api_writer, operator_terminal
from relay_engine.operator_queue import ingest
probe = Path(os.environ.pop('STOP_INTERRUPT_PROBE'))
def verify(message, signature, **kwargs):
    if signature != b'test-signature':
        raise operator_terminal.OperatorCheckRefused('bad_signature')
operator_terminal._verify_signature = verify
real_interrupt = api_writer.StoreWriter._interrupt
interrupted = threading.Event()
def interrupt(connections):
    real_interrupt(connections)
    # In-process, so no cross-process poll runs inside the stop's active window.
    interrupted.set()
    (probe / 'interrupted').touch()
api_writer.StoreWriter._interrupt = staticmethod(interrupt)
real_fence = api_writer.StoreWriter.fence_for_stop
def fence_for_stop(self, attempt):
    fenced = real_fence(self, attempt)
    (probe / 'fence').write_text(f'{fenced} {time.monotonic() < attempt.active}')
    return fenced
api_writer.StoreWriter.fence_for_stop = fence_for_stop
def hold(conn):
    cursor = conn.execute('WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n '
                          'WHERE x < 50) SELECT x FROM n')
    try:
        cursor.fetchone()
        (probe / 'opened').touch()
        interrupted.wait(20)
        try:
            return cursor.fetchall()
        except BaseException as error:
            (probe / 'fetch-error').write_text(str(getattr(error, 'sqlite_errorname', type(error).__name__)))
            raise
    finally:
        cursor.close()
def wait_for(name):
    deadline = time.monotonic() + 20
    while not (probe / name).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
passes = []
def question_ingest_pass(port, projects, now_ms, **kwargs):
    if passes or not (probe / 'armed').exists():
        return 0
    passes.append(1)
    port.catalogue(hold)
    return 0
ingest.question_ingest_pass = question_ingest_pass
real_arm = api_service.ApiService._arm_lifecycle_stop
def arm_lifecycle_stop(self):
    real_arm(self)
    (probe / 'armed').touch()
api_service.ApiService._arm_lifecycle_stop = arm_lifecycle_stop
real_finish = api_service.ApiService._finish_lifecycle_reply
def finish_lifecycle_reply(self):
    if (probe / 'armed').exists():
        wait_for('opened')
    return real_finish(self)
api_service.ApiService._finish_lifecycle_reply = finish_lifecycle_reply
real_serve = api_service.ApiService.serve_forever
def serve_forever(self, *args, **kwargs):
    try:
        return real_serve(self, *args, **kwargs)
    except BaseException as error:
        (probe / 'serve-error').write_text(
            f"{type(error).__name__} {getattr(error, 'sqlite_errorname', None)}")
        raise
api_service.ApiService.serve_forever = serve_forever
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""

    def test_engine_stop_inside_question_ingest_exits_zero(self):
        import runpy
        import select
        import threading

        with ExitStack() as lifetime:
            temporary = lifetime.enter_context(tempfile.TemporaryDirectory(prefix='lc-si-', dir='/tmp'))
            scratch = Path(temporary).resolve()
            home, temporary, probe = scratch / 'home', scratch / 'tmp', scratch / 'probe'
            for folder in (home, temporary, probe):
                folder.mkdir(mode=0o700)
            root = scratch / 'store'
            tools = Path(__file__).resolve().parents[2]
            adt = tools / 'adt'
            env = {k: v for k, v in os.environ.items() if not k.startswith(('ADT_', 'PYTHON'))}
            # The serve's notifier custodian starts without -B; this keeps it
            # from writing bytecode under tools/.
            env.update(HOME=str(home), TMPDIR=str(temporary), PYTHONPATH=str(tools),
                       PYTHONDONTWRITEBYTECODE='1')
            if 'XDG_RUNTIME_DIR' in env:
                xdg_runtime = scratch / 'xdg'
                xdg_runtime.mkdir(mode=0o700)
                env['XDG_RUNTIME_DIR'] = str(xdg_runtime)
            lifetime.enter_context(patch.dict(os.environ, env, clear=True))
            lifetime.enter_context(patch.object(tempfile, 'tempdir', str(temporary)))
            admission = service.admitted_store_fixture(root, service.P, project_name='sender')
            confirm_live = runpy.run_path(str(adt))['confirm_with_service']

            def prove(message, line):
                return b'test-signature'

            reader, writer = os.pipe()
            lifetime.callback(os.close, reader)
            try:
                with service.private_idle(admission, env) as (idle, child_env):
                    process = subprocess.Popen(
                        [sys.executable, '-B', '-c', self.CHILD, str(adt), 'engine', 'serve',
                         '--store-root', str(root), '--seal-root', str(root.with_name(root.name + '-seal')),
                         '--bridge-port', '0'],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        env=dict(child_env, ADT_PRIVATE_RETIREMENT_FD=str(writer),
                                 STOP_INTERRUPT_PROBE=str(probe)),
                        pass_fds=(idle, writer))
            finally:
                os.close(writer)

            def reap():
                if process.poll() is None:
                    process.terminate()
                try:
                    process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate(timeout=5)

            lifetime.callback(reap)
            self.assertTrue(select.select([process.stdout], [], [], 15)[0], 'Engine readiness timed out')
            self.assertTrue(os.fsdecode(process.stdout.readline()).strip(), process.poll())

            def wait_for(name, seconds):
                deadline = time.monotonic() + seconds
                while not (probe / name).exists():
                    if time.monotonic() > deadline or process.poll() is not None:
                        return False
                    time.sleep(0.02)
                return True

            stopped = {}

            def stop():
                out, err = io.StringIO(), io.StringIO()
                try:
                    with (patch.object(lifecycle_cli, '_tty_prove', return_value=prove),
                          redirect_stdout(out), redirect_stderr(err)):
                        stopped['code'] = adt_cli.main(
                            ['engine', 'stop', '--store-root', str(root)],
                            lifecycle_hooks={'prove': prove, 'confirm_live': confirm_live,
                                             'manager_start': None})
                except BaseException as error:
                    stopped['error'] = error
                stopped['output'] = (out.getvalue(), err.getvalue())

            stopping = threading.Thread(target=stop)
            stopping.start()
            opened = wait_for('opened', 15)
            interrupted = opened and wait_for('interrupted', 15)
            stopping.join(30)
            self.assertFalse(stopping.is_alive())
            _, error = process.communicate(timeout=30)
            error = os.fsdecode(error)
            steps = sorted(path.name for path in probe.iterdir())
            self.assertTrue(opened, ('the queue pass did not hold the ingest cursor', steps, error))
            self.assertTrue(interrupted, ('the stop did not interrupt the writer', steps, error))
            self.assertEqual((probe / 'fetch-error').read_text(), 'SQLITE_INTERRUPT')
            self.assertEqual((probe / 'fence').read_text(), 'True True',
                             'the job must end before the active deadline, or the publish answers it')
            serve_error = probe / 'serve-error'
            self.assertFalse(serve_error.exists(),
                             f'serve_forever ended on {serve_error.read_text() if serve_error.exists() else ""}, '
                             f'exit {process.returncode}, stderr {error!r}')
            self.assertNotIn('unexpected error', error)
            self.assertEqual(process.returncode, 0, error)
            self.assertNotIn('error', stopped, stopped)
            self.assertEqual(stopped['code'], 0, stopped['output'])


class ServeStopInsideSagaCalleeTests(unittest.TestCase):
    """Saga indeterminate task note r2: an engine stop that lands inside a saga go-ahead's callee job."""

    # Store's ServeStopInterruptTests window, moved from the question ingest to the
    # saga. The seed records one go-ahead answer in the catalogue. Until the durable
    # Store stop arms, the child's go-ahead apply answers the job unavailable, so
    # the answer stays recorded. The first apply after the arm holds a cursor open
    # on the callee connection, and the reply's stop thread starts once that cursor
    # is open. The fence interrupts the callee job, and the writer answers the turn
    # indeterminate with the fault stop_commit_unknown. The hold waits on an
    # in-process event that the interrupt wrapper sets after the real interrupt
    # returns, so no cross-process poll runs inside the stop's active window.
    # Files in PROBE carry each step back, as in Store's case. callee-raised names
    # the exception the queue port raised from the held callee job, and
    # serve-error the exception that left serve_forever, each with its arguments.
    CHILD = """
import os
from pathlib import Path
import runpy
import sys
import threading
import time
from relay_engine import api_service, api_writer, operator_terminal
from relay_engine.operator_queue import component, notifier, records, saga
probe = Path(os.environ.pop('STOP_INTERRUPT_PROBE'))
# The seeded go-ahead rings. A ring still in flight when the stop lands leaves the
# custodian's receipt open, and the serve then answers a provisional stop with exit 75,
# as the custodian is designed to. This case is about the saga callee, so no pass offers a ring.
def notify_pass(*args, **kwargs):
    return None
notifier.notify_pass = notify_pass
def verify(message, signature, **kwargs):
    if signature != b'test-signature':
        raise operator_terminal.OperatorCheckRefused('bad_signature')
operator_terminal._verify_signature = verify
interrupted = threading.Event()
real_interrupt = api_writer.StoreWriter._interrupt
def interrupt(connections):
    real_interrupt(connections)
    interrupted.set()
    (probe / 'interrupted').touch()
api_writer.StoreWriter._interrupt = staticmethod(interrupt)
real_fence = api_writer.StoreWriter.fence_for_stop
def fence_for_stop(self, attempt):
    fenced = real_fence(self, attempt)
    (probe / 'fence').write_text(f'{fenced} {time.monotonic() < attempt.active}')
    return fenced
api_writer.StoreWriter.fence_for_stop = fence_for_stop
def hold(conn):
    cursor = conn.execute('WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n '
                          'WHERE x < 50) SELECT x FROM n')
    try:
        cursor.fetchone()
        (probe / 'opened').touch()
        interrupted.wait(20)
        try:
            return cursor.fetchall()
        except BaseException as error:
            (probe / 'fetch-error').write_text(str(getattr(error, 'sqlite_errorname', type(error).__name__)))
            raise
    finally:
        cursor.close()
def wait_for(name):
    deadline = time.monotonic() + 20
    while not (probe / name).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
held = []
def apply_authority(conn, job, now_ms):
    if held or not (probe / 'armed').exists():
        raise records.JobUnavailable('fixture_not_armed')
    held.append(job.item_id)
    (probe / 'callee-job').write_text(job.kind)
    hold(conn)
    raise RuntimeError('the held callee read was not interrupted')
saga.apply_authority = apply_authority
real_callee = component.PlatformJobPort.callee_ledger
def callee_ledger(self, project_id, fn):
    try:
        return real_callee(self, project_id, fn)
    except BaseException as error:
        if held:
            (probe / 'callee-raised').write_text(f'{type(error).__name__} {error.args!r}')
        raise
component.PlatformJobPort.callee_ledger = callee_ledger
real_arm = api_service.ApiService._arm_lifecycle_stop
def arm_lifecycle_stop(self):
    real_arm(self)
    (probe / 'armed').touch()
api_service.ApiService._arm_lifecycle_stop = arm_lifecycle_stop
real_finish = api_service.ApiService._finish_lifecycle_reply
def finish_lifecycle_reply(self):
    if (probe / 'armed').exists():
        wait_for('opened')
    return real_finish(self)
api_service.ApiService._finish_lifecycle_reply = finish_lifecycle_reply
real_serve = api_service.ApiService.serve_forever
def serve_forever(self, *args, **kwargs):
    try:
        return real_serve(self, *args, **kwargs)
    except BaseException as error:
        (probe / 'serve-error').write_text(f'{type(error).__name__} {error.args!r}')
        raise
api_service.ApiService.serve_forever = serve_forever
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""

    @staticmethod
    def seed(root):
        from relay_engine.api_principals import OperatorPrincipal, ServicePrincipal
        from relay_engine.operator_queue import kinds, records, saga

        pins = dict(claim_id='claim-served', repository_id='repo', pr=24, head='0' * 40,
                    target_branch='main', verification_state='pending', blocking_findings=[],
                    reviewer='assigned')
        with closing(store_layout.open_catalogue(root)) as conn:
            raised = records.raise_item(conn, ServicePrincipal('authority_service'),
                records.RaiseRequest('merge_go_ahead', None, service.P, {'sentence': 'Go ahead'},
                                     pins, dict(claim_id=pins['claim_id'], head=pins['head']),
                                     'raise-served-go-ahead'),
                1, enabled=kinds.ENABLED_TAGS)
            assert isinstance(raised, records.RaiseResult), raised
            answer = saga.record_answer(conn, OperatorPrincipal('page'), raised.item_id, raised.revision,
                {'choice': 'go_ahead', 'text': ''}, 'answer-served-go-ahead', 1,
                frank_conformed=False, top_seat_address=None)
            assert answer['state'] == 'applying', answer
            conn.commit()

    def test_engine_stop_inside_saga_callee_exits_zero(self):
        import runpy
        import select
        import threading

        with ExitStack() as lifetime:
            temporary = lifetime.enter_context(tempfile.TemporaryDirectory(prefix='lc-sc-', dir='/tmp'))
            scratch = Path(temporary).resolve()
            home, temporary, probe = scratch / 'home', scratch / 'tmp', scratch / 'probe'
            for folder in (home, temporary, probe):
                folder.mkdir(mode=0o700)
            root = scratch / 'store'
            tools = Path(__file__).resolve().parents[2]
            adt = tools / 'adt'
            env = {k: v for k, v in os.environ.items() if not k.startswith(('ADT_', 'PYTHON'))}
            # The serve's notifier custodian starts without -B; this keeps it
            # from writing bytecode under tools/.
            env.update(HOME=str(home), TMPDIR=str(temporary), PYTHONPATH=str(tools),
                       PYTHONDONTWRITEBYTECODE='1')
            if 'XDG_RUNTIME_DIR' in env:
                xdg_runtime = scratch / 'xdg'
                xdg_runtime.mkdir(mode=0o700)
                env['XDG_RUNTIME_DIR'] = str(xdg_runtime)
            lifetime.enter_context(patch.dict(os.environ, env, clear=True))
            lifetime.enter_context(patch.object(tempfile, 'tempdir', str(temporary)))
            admission = service.admitted_store_fixture(root, service.P, project_name='sender', seed=self.seed)
            confirm_live = runpy.run_path(str(adt))['confirm_with_service']

            def prove(message, line):
                return b'test-signature'

            reader, writer = os.pipe()
            lifetime.callback(os.close, reader)
            try:
                with service.private_idle(admission, env) as (idle, child_env):
                    process = subprocess.Popen(
                        [sys.executable, '-B', '-c', self.CHILD, str(adt), 'engine', 'serve',
                         '--store-root', str(root), '--seal-root', str(root.with_name(root.name + '-seal')),
                         '--bridge-port', '0'],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        env=dict(child_env, ADT_PRIVATE_RETIREMENT_FD=str(writer),
                                 STOP_INTERRUPT_PROBE=str(probe)),
                        pass_fds=(idle, writer))
            finally:
                os.close(writer)

            def reap():
                (probe / 'release').touch()
                if process.poll() is None:
                    process.terminate()
                try:
                    process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate(timeout=5)

            lifetime.callback(reap)
            self.assertTrue(select.select([process.stdout], [], [], 15)[0], 'Engine readiness timed out')
            self.assertTrue(os.fsdecode(process.stdout.readline()).strip(), process.poll())

            def wait_for(name, seconds):
                deadline = time.monotonic() + seconds
                while not (probe / name).exists():
                    if time.monotonic() > deadline or process.poll() is not None:
                        return False
                    time.sleep(0.02)
                return True

            stopped = {}

            def stop():
                out, err = io.StringIO(), io.StringIO()
                try:
                    with (patch.object(lifecycle_cli, '_tty_prove', return_value=prove),
                          redirect_stdout(out), redirect_stderr(err)):
                        stopped['code'] = adt_cli.main(
                            ['engine', 'stop', '--store-root', str(root)],
                            lifecycle_hooks={'prove': prove, 'confirm_live': confirm_live,
                                             'manager_start': None})
                except BaseException as error:
                    stopped['error'] = error
                stopped['output'] = (out.getvalue(), err.getvalue())

            stopping = threading.Thread(target=stop)
            stopping.start()
            opened = wait_for('opened', 15)
            interrupted = opened and wait_for('interrupted', 15)
            (probe / 'release').touch()
            stopping.join(30)
            self.assertFalse(stopping.is_alive())
            _, error = process.communicate(timeout=30)
            error = os.fsdecode(error)
            steps = sorted(path.name for path in probe.iterdir())
            self.assertTrue(opened, ('the saga did not hold the callee cursor', steps, error))
            self.assertEqual((probe / 'callee-job').read_text(), 'merge_go_ahead')
            self.assertTrue(interrupted, ('the stop did not interrupt the writer', steps, error))
            self.assertEqual((probe / 'fetch-error').read_text(), 'SQLITE_INTERRUPT')
            self.assertEqual((probe / 'fence').read_text(), 'True True',
                             'the job must end before the active deadline, or the publish answers it')
            # The new clause in reconcile_pass caught this exception, not another arm.
            self.assertEqual((probe / 'callee-raised').read_text(), "TurnIndeterminate ('stop_commit_unknown',)")
            serve_error = probe / 'serve-error'
            self.assertFalse(serve_error.exists(),
                             f'serve_forever ended on {serve_error.read_text() if serve_error.exists() else ""}, '
                             f'exit {process.returncode}, stderr {error!r}')
            self.assertNotIn('unexpected error', error)
            self.assertEqual(process.returncode, 0, error)
            self.assertNotIn('error', stopped, stopped)
            self.assertEqual(stopped['code'], 0, stopped['output'])
