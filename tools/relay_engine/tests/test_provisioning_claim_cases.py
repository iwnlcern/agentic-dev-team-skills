"""Creation, existing-project team opening and the existing claim path."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import itertools
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from relay_engine import api_client, api_platform, api_provisioning_service, api_writer
from relay_engine import approval_seal, provisioning_files, store_create, store_layout, store_steps
from relay_engine.submit import new_uuid7
from relay_engine.tests import test_provisioning_claim as existing
from relay_engine.tests.test_api_service import admitted_store_fixture, runtime_home


class ProvisioningClaimCases(unittest.TestCase):
    success = existing.ClaimTests.success
    refuse = existing.ClaimTests.refuse

    def setUp(self):
        runtime_home(self)
        scratch = tempfile.TemporaryDirectory(prefix='pc-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name) / 's'
        self.clock = itertools.count(1_700_000_010_000)
        self.keys = {}

    def start(self, **kwargs):
        seal = self.enterContext(ExitStack())
        existing.ClaimTests.start(self, **kwargs)
        seal.enter_context(approval_seal.install_for_root(
            (self.root.parent / 'served-seal').resolve(),
            clock_ms=lambda: next(self.clock), report=lambda _: None))

    def request(self, project='project', team='new-team', **fields):
        return dict(role='planner', project=project, team=team,
                    key_id=new_uuid7(next(self.clock))) | fields

    def claim(self, request):
        with closing(api_client.ApiClient.open(self.ready)) as client:
            return client.call('seat.claim', request)

    def route(self, name):
        with closing(store_layout.open_catalogue_readonly(self.root)) as conn:
            return conn.execute('SELECT project_id,state FROM project_routes WHERE name=?',
                                (name,)).fetchall()

    def query(self, project, sql, args=()):
        with closing(store_layout.open_ledger_readonly(self.root, project)) as conn:
            return conn.execute(sql, args).fetchall()

    def seed_pending(self, name, *, ledger=False, held_by_job=None):
        now = next(self.clock)
        project = new_uuid7(now)
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_layout.reserve_project(conn, project, name, now, held_by_job=held_by_job)
        if ledger:
            self.prepare_ledger(project)
            with closing(store_layout.open_ledger(self.root, project, create=True)) as conn, conn:
                conn.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,?)',
                             (project, name, now)).close()
        return project

    def prepare_ledger(self, project):
        # Match Store's guarded creation modes before SQLite opens the file.
        ledger = store_layout.ledger_path(self.root, project)
        ledger.parent.mkdir(mode=0o700)
        ledger.touch(mode=0o600, exist_ok=False)

    def opened(self, request, answer, project=None, parent=None):
        result = self.success(answer)
        name, team = request['project'], request['team']
        [(project_id, state)] = self.route(name)
        self.assertEqual(state, 'active')
        if project is not None:
            self.assertEqual(project_id, project)
        self.assertIn(project_id, self.service.writer.served_projects())
        [(saved_name, top)] = self.query(project_id, 'SELECT name,top_seat_id FROM projects')
        self.assertEqual(saved_name, name)
        [(team_id, saved_parent)] = self.query(project_id,
            'SELECT id,parent_instance_id FROM team_instances WHERE name=?', (team,))
        self.assertEqual(saved_parent, parent)
        seats = dict((role, (seat, state)) for role, seat, state in self.query(project_id,
            'SELECT role,id,state FROM seats WHERE team_instance_id=?', (team_id,)))
        self.assertEqual(set(seats), {'planner', 'implementer'})
        self.assertEqual(seats['planner'][1], 'occupied')
        self.assertEqual(seats['implementer'][1], 'vacant')
        [(key,)] = self.query(project_id,
            'SELECT key_id FROM seat_occupants WHERE seat_id=? AND ended_at IS NULL',
            (seats['planner'][0],))
        self.assertEqual(key, request['key_id'])
        self.assertEqual(result['seat_address'], f'{team}.planner@{name}')
        key_file = Path(result['key_path'])
        self.assertTrue(key_file.is_file())
        self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(key_file.parent.glob('*.key')), [key_file])
        return project_id, top, seats['planner'][0]

    def test_three_cases(self):
        self.start()
        request = self.request('new-project')
        self.assertEqual(self.route('new-project'), [])
        project, top, planner = self.opened(request, self.claim(request))
        self.assertEqual(top, planner)
        [(parent,)] = self.query(project, 'SELECT id FROM team_instances WHERE name=?',
                                 ('new-team',))
        child = self.request('new-project', 'child-team', parent='new-team')
        first = self.claim(child)
        self.opened(child, first, project, parent)
        self.assertEqual(self.claim(child), first)
        self.refuse(self.claim(self.request('new-project', 'child-team', parent='new-team')),
                    'E_API_CONFLICT', 'seat_claimed')

    def test_creation_resume(self):
        self.start()
        for step in (1, 2):
            with self.subTest(step=step):
                name = f'resume-{step}'
                project = self.seed_pending(name, ledger=step == 2)
                request = self.request(name)
                self.opened(request, self.claim(request), project)
        project = self.seed_pending('two-resumers')
        requests = [self.request('two-resumers') for _ in range(2)]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.claim, requests))
        for request, result in zip(requests, results):
            if not isinstance(result, api_client.ApiErrorValue):
                self.opened(request, result, project)
        self.assertEqual(sum(not isinstance(result, api_client.ApiErrorValue)
                             for result in results), 1)
        self.assertEqual(self.route('two-resumers'), [(project, 'active')])
        [(count,)] = self.query(project, 'SELECT count(*) FROM projects')
        self.assertEqual(count, 1)

    def start_restored(self):
        projects = []
        def seed(root):
            project = self.seed_pending('restored')
            self.prepare_ledger(project)
            with tempfile.TemporaryDirectory(prefix='restore-seal-', dir=root.parent) as scratch:
                with approval_seal.install_for_root(Path(scratch).resolve(),
                                                    clock_ms=lambda: next(self.clock),
                                                    report=lambda _: None):
                    store_create.finish_creation(store_steps.DirectTurns(root), project)
            projects.append(project)
        admission = admitted_store_fixture(self.root, existing.fixture.PROJECT,
                                           project_name='project', seed=seed)
        self.start(receipt=admission.receipt)
        [project] = projects
        self.assertEqual(self.route('restored'), [(project, 'active')])
        self.assertEqual(self.query(project, 'SELECT top_seat_id FROM projects'), [(None,)])
        self.assertEqual(self.query(project, 'SELECT id FROM team_instances'), [])
        return project

    def test_restore_finished_creation_then_claim(self):
        project = self.start_restored()
        request = self.request('restored')
        _, top, planner = self.opened(request, self.claim(request), project)
        self.assertEqual(top, planner)

    def test_claim_on_restored_active_project_without_team(self):
        project = self.start_restored()
        existing.fixture.wait_for_served(self.service, project)
        request = self.request('restored', 'recovered')
        with patch.object(api_writer.StoreWriter, 'request_project_create',
                          side_effect=AssertionError('active route must not request creation')):
            self.opened(request, self.claim(request), project)

    def test_second_team_keeps_top_seat_id(self):
        project = self.start_restored()
        first = self.request('restored', 'first')
        _, original, planner = self.opened(first, self.claim(first), project)
        self.assertEqual(original, planner)
        second = self.request('restored', 'second')
        _, current, second_planner = self.opened(second, self.claim(second), project)
        self.assertEqual(current, original)
        self.assertNotEqual(second_planner, original)

    def test_concurrent_team_open(self):
        self.start()
        requests = [self.request() for _ in range(2)]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.claim, requests))
        winners = [i for i, answer in enumerate(results)
                   if not isinstance(answer, api_client.ApiErrorValue)]
        self.assertEqual(len(winners), 1, results)
        [winner] = winners
        self.opened(requests[winner], results[winner], existing.fixture.PROJECT)
        self.refuse(results[1 - winner], 'E_API_CONFLICT', 'seat_claimed')

    def test_team_open_refusals(self):
        def seed(conn):
            conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by,closed_at)"
                         " VALUES (?,?, 'closed-team','pair',1,'operator',2)",
                         (existing.TEAM, existing.fixture.PROJECT)).close()
        self.start(seed=seed)
        project = existing.fixture.PROJECT
        def census():
            return (self.query(project, 'SELECT id FROM team_instances ORDER BY id'),
                    self.query(project, 'SELECT id FROM seats ORDER BY id'))
        baseline = census()
        closed = self.claim(self.request(team='closed-team'))
        self.assertEqual(census(), baseline)
        self.refuse(closed, 'E_API_AUTH', 'seat_stood_down')
        self.refuse(self.claim(self.request(team='closed-team', role='domain-planner')),
                    'E_API_CONFLICT', 'top_role_mismatch')
        self.assertEqual(census(), baseline)
        self.refuse(self.claim(self.request(parent='closed-team')), 'E_API_NOT_FOUND', 'seat_unknown')
        self.refuse(self.claim(self.request(parent='absent')), 'E_API_NOT_FOUND', 'seat_unknown')
        self.assertEqual(census(), baseline)

    def test_team_name_forms(self):
        self.start()
        request = self.request(team='project')
        self.opened(request, self.claim(request), existing.fixture.PROJECT)
        self.refuse(self.claim(self.request(team='bad team')), 'E_API_PROTOCOL', 'invalid_args')

    def test_claim_creates_through_real_service(self):
        with patch.object(api_platform, 'build_platform', wraps=api_platform.build_platform) as build:
            self.start()
        build.assert_called()
        request = self.request('real-new-project')
        self.assertEqual(self.route(request['project']), [])
        self.opened(request, self.claim(request))

    def test_create_answers_map(self):
        self.start()
        for answer, code, cause in (
            ('project_held', 'E_API_CONFLICT', 'project_held'),
            ('held', 'E_API_UNAVAILABLE', 'runtime_not_ready'),
            ('refused', 'E_API_INTERNAL', 'handler_fault'),
            ('stopped', 'E_API_UNAVAILABLE', 'runtime_not_ready'),
            ('not_served', 'E_API_UNAVAILABLE', 'runtime_not_ready'),
            ('indeterminate', 'E_API_INTERNAL', 'handler_fault'),
        ):
            with self.subTest(answer=answer):
                request = self.request(f'answer-{answer.replace("_", "-")}')
                with patch.object(api_writer.StoreWriter, 'request_project_create',
                                  return_value=api_writer.CreateAnswer(None, None, answer)) as handoff:
                    self.refuse(self.claim(request), code, cause)
                handoff.assert_called_once()
                self.assertEqual(self.route(request['project']), [])

    def test_nonserved_creation_does_not_reserve_or_submit(self):
        self.start()
        for answer, code, cause in (
            ('held', 'E_API_UNAVAILABLE', 'runtime_not_ready'),
            ('stopped', 'E_API_UNAVAILABLE', 'runtime_not_ready'),
            ('refused', 'E_API_INTERNAL', 'handler_fault'),
            ('not_served', 'E_API_UNAVAILABLE', 'runtime_not_ready'),
        ):
            with self.subTest(answer=answer):
                request = self.request('answer-' + answer.replace('_', '-'))
                port = Mock(spec=api_writer.StorePort)
                port.request_project_create.return_value = api_writer.CreateAnswer(
                    existing.fixture.PROJECT, 'created', answer)
                service = api_provisioning_service.ProvisioningService(
                    SimpleNamespace(port=port, clock=lambda: next(self.clock), store_root=self.root))
                with patch.object(service, '_reserve', wraps=service._reserve) as reserve:
                    result = service.claim(request)
                port.request_project_create.assert_called_once()
                reserve.assert_not_called()
                port.submit_declared.assert_not_called()
                port.submit.assert_not_called()
                self.assertEqual((result.code, result.cause_kind), (code, cause))

    def test_parent_refused_before_creation_or_reservation(self):
        self.start()
        project = self.seed_pending('existing-pending')
        for name, rows in (('absent', []), ('existing-pending', [(project, 'creating')])):
            with self.subTest(name=name):
                request = self.request(name, parent='not-open')
                port = Mock(spec=api_writer.StorePort)
                port.request_project_create.return_value = api_writer.CreateAnswer(
                    None, None, 'timeout')
                service = api_provisioning_service.ProvisioningService(
                    SimpleNamespace(port=port, clock=lambda: next(self.clock), store_root=self.root))
                with patch.object(service, '_reserve', wraps=service._reserve) as reserve:
                    result = service.claim(request)
                port.request_project_create.assert_not_called()
                reserve.assert_not_called()
                port.submit_declared.assert_not_called()
                port.submit.assert_not_called()
                self.assertEqual((result.code, result.cause_kind), ('E_API_NOT_FOUND', 'seat_unknown'))
                self.assertEqual(self.route(name), rows)
                with closing(store_layout.open_catalogue_readonly(self.root)) as catalogue:
                    self.assertIsNone(store_layout.route_key(catalogue, request['key_id']))

    def test_held_creating_project_precedes_missing_parent(self):
        self.start()
        holder = new_uuid7(next(self.clock))
        project = self.seed_pending('held-pending', held_by_job=holder)
        request = self.request('held-pending', parent='not-open')
        port = Mock(spec=api_writer.StorePort)
        service = api_provisioning_service.ProvisioningService(
            SimpleNamespace(port=port, clock=lambda: next(self.clock), store_root=self.root))
        with patch.object(service, '_reserve', wraps=service._reserve) as reserve:
            result = service.claim(request)
        port.request_project_create.assert_not_called()
        reserve.assert_not_called()
        port.submit_declared.assert_not_called()
        port.submit.assert_not_called()
        self.assertEqual((result.code, result.cause_kind), ('E_API_CONFLICT', 'project_held'))
        with closing(store_layout.open_catalogue_readonly(self.root)) as catalogue:
            self.assertEqual(catalogue.execute(
                'SELECT project_id,state,held_by_job FROM project_routes WHERE name=?',
                ('held-pending',)).fetchall(), [(project, 'creating', holder)])
            self.assertIsNone(store_layout.route_key(catalogue, request['key_id']))

    def test_rolled_back_new_team_removes_published_key_folder(self):
        self.start()
        request = self.request()
        project = existing.fixture.PROJECT
        writer = self.service.writer
        permit = writer._permit_commit
        publish = provisioning_files.publish_file
        published = []

        def observe_publish(path, contents):
            created = publish(path, contents)
            self.assertTrue(created and Path(path).is_file())
            published.append(Path(path))
            return created

        def refuse_claim_commit():
            job = writer._active_request.job
            if isinstance(job, api_provisioning_service.ProvisionJob):
                self.assertTrue(published and published[-1].is_file())
                return False
            return permit()

        with (patch.object(provisioning_files, 'publish_file', side_effect=observe_publish),
              patch.object(writer, '_permit_commit', side_effect=refuse_claim_commit)):
            self.refuse(self.claim(request), 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual(len(published), 1)
        self.assertEqual(self.query(project, 'SELECT id FROM team_instances WHERE name=?',
                                    (request['team'],)), [])
        self.assertEqual(self.query(project, 'SELECT id FROM seat_occupants WHERE key_id=?',
                                    (request['key_id'],)), [])
        self.assertFalse(published[0].parent.exists(), 'non-commit orphaned a new seat key folder')
        reply = self.claim(request)
        self.opened(request, reply, project)
        self.assertNotEqual(Path(self.success(reply)['key_path']).parent, published[0].parent)

    def test_raised_submit_preserves_key_when_job_committed(self):
        self.start()
        request = self.request()
        project = existing.fixture.PROJECT
        writer = self.service.writer
        submit = writer.submit
        committed = []

        def lose_return(project_id, job):
            outcome = submit(project_id, job)
            self.assertTrue(outcome.commit and not outcome.indeterminate)
            committed.append(Path(outcome.value.key_path))
            raise sqlite3.OperationalError('lost submit result')

        with patch.object(writer, 'submit', side_effect=lose_return):
            self.refuse(self.claim(request), 'E_API_UNAVAILABLE', 'runtime_not_ready')
        self.assertEqual(len(committed), 1)
        self.assertTrue(committed[0].is_file(), 'raised submit destroyed a committed key')
        reply = self.claim(request)
        self.opened(request, reply, project)
        self.assertEqual(Path(self.success(reply)['key_path']), committed[0])

    def test_stop_commit_unknown_preserves_published_key_folder(self):
        self.start()
        request = self.request()
        project = existing.fixture.PROJECT
        writer = self.service.writer
        submit = writer.submit
        committed = []

        def stop_reply(project_id, job):
            outcome = submit(project_id, job)
            self.assertTrue(outcome.commit and not outcome.indeterminate)
            committed.append(Path(outcome.value.key_path))
            # Model the stop reply seen by the handler when the writer may
            # already have committed, hiding the actual committed result.
            return api_writer.JobOutcome(False, None, True, 'stop_commit_unknown')

        with patch.object(writer, 'submit', side_effect=stop_reply):
            self.refuse(self.claim(request), 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual(len(committed), 1)
        self.assertTrue(committed[0].is_file(), 'indeterminate stop destroyed a committed key')
        reply = self.claim(request)
        self.opened(request, reply, project)
        self.assertEqual(Path(self.success(reply)['key_path']), committed[0])

    def test_claim_body_raise_removes_published_key_folder(self):
        self.start()
        request = self.request()
        project = existing.fixture.PROJECT
        published = []

        def fail_outbox(conn, *, project_id, seat_id, **_):
            path = store_layout.key_path(self.root, project_id, seat_id, request['key_id'])
            self.assertTrue(path.is_file())
            published.append(path)
            raise ValueError('fixture: claim body raised after key publication')

        with patch.object(api_provisioning_service.lifecycle_outbox, 'append_seat_row',
                          side_effect=fail_outbox):
            self.refuse(self.claim(request), 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual(len(published), 1)
        self.assertEqual(self.query(project, 'SELECT id FROM team_instances WHERE name=?',
                                    (request['team'],)), [])
        self.assertEqual(self.query(project, 'SELECT id FROM seat_occupants WHERE key_id=?',
                                    (request['key_id'],)), [])
        self.assertFalse(published[0].parent.exists(), 'claim body raise orphaned a key folder')

    def test_discard_during_publication_removes_late_key_folder(self):
        self.start()
        request = self.request()
        project = existing.fixture.PROJECT
        writer = self.service.writer
        permit = writer._permit_commit
        publish = provisioning_files.publish_file
        published = []

        def discard_before_handoff(path, contents):
            created = publish(path, contents)
            path = Path(path)
            self.assertTrue(created and path.is_file())
            published.append(path)
            # Put the caller's discard between file publication and the
            # folder handoff without relying on a scheduling or sleep race.
            writer._active_request.job.publication.discard()
            self.assertTrue(path.is_file(), 'discard ran after the handoff')
            return created

        def refuse_claim_commit():
            if isinstance(writer._active_request.job, api_provisioning_service.ProvisionJob):
                return False
            return permit()

        with (patch.object(provisioning_files, 'publish_file', side_effect=discard_before_handoff),
              patch.object(writer, '_permit_commit', side_effect=refuse_claim_commit)):
            self.refuse(self.claim(request), 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual(len(published), 1)
        self.assertEqual(self.query(project, 'SELECT id FROM team_instances WHERE name=?',
                                    (request['team'],)), [])
        self.assertEqual(self.query(project, 'SELECT id FROM seat_occupants WHERE key_id=?',
                                    (request['key_id'],)), [])
        self.assertFalse(published[0].parent.exists(), 'late publication orphaned a key folder')

    def test_create_timeout_then_retry(self):
        self.start()
        request = self.request('late-project')
        self.assertEqual(api_writer.CREATE_WAIT_S, 30)
        finished = threading.Event()
        run = self.service.writer._run_creation

        def observe_creation(item):
            try:
                run(item)
            finally:
                finished.set()

        with (patch.object(self.service.writer, '_run_creation', side_effect=observe_creation),
              patch.object(api_writer._CreateReply, 'wait',
                           return_value=api_writer.CreateAnswer(None, None, 'timeout'))):
            self.refuse(self.claim(request), 'E_API_UNAVAILABLE', 'runtime_not_ready')
            self.assertTrue(finished.wait(5))
        [(project, _)] = self.route(request['project'])
        self.assertEqual(self.query(project, 'SELECT * FROM seat_occupants'), [])
        self.opened(request, self.claim(request), project)

    def test_create_indeterminate_then_retry(self):
        self.start()
        request = self.request('uncertain-project')
        project = self.seed_pending('uncertain-project')
        with patch.object(api_writer.StoreWriter, 'request_project_create',
                          return_value=api_writer.CreateAnswer(project, None, 'indeterminate')):
            self.refuse(self.claim(request), 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual(self.route('uncertain-project'), [(project, 'creating')])
        self.opened(request, self.claim(request), project)
