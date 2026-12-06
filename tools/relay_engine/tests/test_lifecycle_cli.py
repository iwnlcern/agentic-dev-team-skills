"""Observation, terminal rendering and real socket parity for engine status."""
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from relay_engine import adt_cli, api_client, api_wire, api_writer, jcs, lifecycle_paths
from relay_engine import lifecycle_cli, lifecycle_state as state
from relay_engine import store_backup, store_cli, store_layout
from relay_engine.tests import test_api_lifecycle_page as page, test_api_service as service

KEYS = ('state', 'pid', 'held_causes', 'stopped_at', 'stopped_by', 'holder', 'projects')
STAMP = '2026-05-02T17:05:00Z'
BUILD = 'a' * 64
RUNNING = 'The engine is running (process 4242).'
RESTART = (' Run adt engine stop, then adt engine start; if this line repeats, '
           'the store needs the operator.')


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
                    self.assertTrue(text.endswith('. Start it with: adt engine start\n'))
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
                  patch.object(state, '_read_stops', return_value=()) as stops):
                if name in ('answered', 'malformed'):
                    probe.return_value = state.ProbeResult('answered', status if name == 'answered' else {}, BUILD)
                elif name in ('refused', 'timeout'):
                    probe.return_value = state.ProbeResult(name, None, None)
                else:
                    ready_reader.side_effect = api_client.LocalRefusal('ready_file_invalid')
                if name == 'stopped':
                    stops.return_value = (SimpleNamespace(scope='store', stopped_at=STAMP, stopped_by='operator'),)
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
            self.assertEqual(text.splitlines(), [
                RUNNING + ' The store is held: store_job_open, catalogue_faulted, ingest_fault.',
                'The engine store is held (store_job_open).' + RESTART,
                "The engine's catalogue faulted." + RESTART,
                "The engine's startup ingest failed." + RESTART,
            ])
            probe.return_value = state.ProbeResult('answered', dict(answered, held_causes=[]), BUILD)
            self.assertEqual(self.run_status(), (0, RUNNING + '\n'))
            self.assertEqual(probe.call_count, 2)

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
            self.assertEqual(self.run_status(), (0, RUNNING + '\n'
                             'Project Étoile is served.\n'
                             'Project launch is not served yet; the engine is still starting it.\n'
                             "Project oak grove is stopped since 2026-05-02 10:05. "
                             "Start it with: adt engine start --project 'oak grove'\n"))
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
              patch.object(lifecycle_cli, 'printed_stop_time',
                           side_effect=lambda stored: format_time(stored, to_local=to_local)) as convert):
            self.assertEqual(self.run_status(), (0, 'The engine is stopped since 2026-05-02 10:05. '
                                                 'Start it with: adt engine start\n'))
        convert.assert_called_once_with(STAMP)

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
