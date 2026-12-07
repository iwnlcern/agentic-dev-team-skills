"""Offline report-confirmation command against real local locks and journals."""
from contextlib import closing, redirect_stdout
import errno
import hashlib
import io
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

from relay_engine import adt_cli, lifecycle_lock, operator_terminal, store_backup
from relay_engine import store_items, store_layout, store_steps
from relay_engine.api_principals import OperatorPrincipal, ServicePrincipal
from relay_engine.operator_check_words import refusal_line, render_act_line


JOB = '01888888-8888-7888-8888-888888888889'



class _TerminalSubclass(OperatorPrincipal):
    pass


def _invalid_terminal_returns():
    return (OperatorPrincipal('page'), ServicePrincipal('approval_seal'),
            SimpleNamespace(surface='terminal'), _TerminalSubclass('terminal'))


def _invalid_principal_line():
    return refusal_line(operator_terminal.OperatorCheckRefused('invalid_principal')) + '\n'


class TestStoreRootDefault(unittest.TestCase):
    def test_store_commands_default_to_account_store(self):
        from unittest import mock
        from relay_engine import store_cli, submit

        commands = (
            ('confirm-report', JOB),
            ('migrate', 'start', 'project', 'old-root'),
            ('migrate', 'continue', JOB),
            ('migrate', 'undo', JOB),
            ('unmark', JOB),
        )
        with tempfile.TemporaryDirectory() as tmp:
            account_home = Path(tmp) / 'account-home'
            ambient_home = Path(tmp) / 'ambient-home'
            account_home.mkdir()
            ambient_home.mkdir()
            group = store_cli.store_group(None, stdout=io.StringIO())
            with mock.patch.dict(os.environ, {'HOME': str(ambient_home)}), \
                 mock.patch.object(submit, '_home', return_value=str(account_home)), \
                 mock.patch.object(store_cli, 'held_store',
                                   side_effect=store_cli.StoreBusy(None)) as held_store:
                for command in commands:
                    for given, expected in (((), account_home / '.adt'),
                                            (('--store-root', str(ambient_home)), ambient_home)):
                        with self.subTest(command=command, given=given):
                            held_store.reset_mock()
                            self.assertEqual(adt_cli.main(['store', *command, *given], groups=(group,)), 1)
                            held_store.assert_called_once()
                            self.assertEqual(held_store.call_args.args[0], expected.resolve())

    def test_store_parser_does_not_look_up_account_home(self):
        from unittest import mock
        from relay_engine import account_paths, store_cli, submit

        with mock.patch.object(account_paths, 'account_home',
                               side_effect=AssertionError('parser looked up account home')), \
             mock.patch.object(submit, '_home',
                               side_effect=AssertionError('parser looked up Store home')):
            parser = adt_cli._parser((store_cli.store_group(None),))
            parser.parse_args(['store', 'confirm-report', JOB])


class TestConfirmReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'store'
        store_layout.open_catalogue(self.root).close()
        self.lock = self.root / 'api-service.lock'
        if not self.lock.exists():
            self.lock.touch(mode=0o600)
        self.folder = self.root / 'recovery' / JOB
        self.folder.mkdir(mode=0o700, parents=True)
        self.journal = store_steps.open_journal(self.folder, create=True)
        self.addCleanup(self.journal.close)
        self.report = self.folder / 'report.txt'
        self.report.write_bytes(b'Operator report\n')
        self.report.chmod(0o600)
        self.digest = hashlib.sha256(self.report.read_bytes()).hexdigest()
        self.calls = []

    def item(self):
        with closing(store_backup._offline_read(store_layout.catalogue_path(self.root))) as conn:
            return store_items.find_raise(conn, kind='report_awaiting_confirmation',
                                          subject=JOB, project_id=None)

    def raise_item(self, *, report_path=None):
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_items.ensure_raise(conn, kind='report_awaiting_confirmation', subject=JOB,
                                     project_id=None, at_ms=1, fields={
                                         'report_path': str(self.report if report_path is None else report_path),
                                         'report_sha256': self.digest})

    def passed(self, purpose, args, *, store_id):
        self.calls.append((purpose, args, store_id))
        self.assertEqual(lifecycle_lock.read_record(self.lock),
                         lifecycle_lock.HolderRecord(os.getpid(), 'adt store confirm-report'))
        return OperatorPrincipal('terminal')

    def command(self, confirm=None):
        from relay_engine import store_cli
        out = io.StringIO()
        with redirect_stdout(out):
            result = adt_cli.main(['store', 'confirm-report', JOB, '--store-root', str(self.root)],
                                  groups=(store_cli.store_group(confirm or self.passed),))
        return result, out.getvalue()

    def test_confirmation_takes_operator_check(self):
        unfinished = f'Job {JOB} has not finished; there is no report to confirm.\n'
        self.assertEqual(self.command(), (1, unfinished))
        self.raise_item()
        intent = self.journal.intent('restore-await', JOB, None, str(self.report))
        self.assertEqual(self.command(), (1, unfinished))
        self.journal.receipt(intent, {'item_id': self.item().id})
        self.assertEqual(self.command(), (1, unfinished))
        self.assertFalse(self.calls)
        self.journal.checkpoint('restore-done', True)

        def refused(*args, **kwargs):
            self.passed(*args, **kwargs)
            raise operator_terminal.OperatorCheckRefused('not_installed')

        self.assertEqual(self.command(refused)[0], 1)
        self.assertIsNone(self.item().end_id)
        shown = f'Report for job {JOB}: {self.report}\nIts SHA-256: {self.digest}\n'
        self.assertEqual(self.command(), (
            0, shown + f'The report for job {JOB} is confirmed; its projects join at the next engine start.\n'))
        self.assertEqual(self.calls[-1], ('report_confirmation', {
            'store_root': str(self.root), 'job': JOB, 'report_sha256': self.digest,
        }, store_layout.read_store_id(self.root)))
        item = self.item()
        with closing(store_backup._offline_read(store_layout.catalogue_path(self.root))) as conn:
            end = store_items.read_item(conn, item.end_id)
            self.assertEqual(end.fields, {'report_sha256': self.digest, 'principal': 'terminal'})
        self.assertEqual(self.command(), (
            0, f'The report for job {JOB} was already confirmed; nothing changed.\n'))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.lock.read_bytes(), b'')

    def test_confirmation_rejects_invalid_returned_principals(self):
        self.raise_item()
        self.journal.checkpoint('restore-done', True)
        report = self.report.read_bytes()
        for value in _invalid_terminal_returns():
            with self.subTest(value=value):
                status, words = self.command(lambda *_a, **_kw: value)
                self.assertEqual(status, 1, words)
                self.assertTrue(words.endswith(_invalid_principal_line()), words)
                self.assertIsNone(self.item().end_id)
                self.assertEqual(self.report.read_bytes(), report)
                self.assertEqual(self.lock.read_bytes(), b'')

    def test_changed_report_is_not_confirmed(self):
        self.raise_item()
        self.journal.checkpoint('restore-done', True)

        def change(*args, **kwargs):
            principal = self.passed(*args, **kwargs)
            self.report.write_bytes(b'Not what was shown\n')
            return principal

        status, words = self.command(change)
        self.assertEqual(status, 1)
        self.assertTrue(words.endswith(f'The report for job {JOB} changed since it was shown; nothing changed.\n'))
        self.assertIsNone(self.item().end_id)

    def test_running_engine_does_not_prompt_or_clear_holder(self):
        with store_layout.IncumbentGuard.acquire(self.root) as guard:
            lifecycle_lock.write_record(guard._lock_fd, lifecycle_lock.HolderRecord(os.getpid(), 'engine'))
            original = self.lock.read_bytes()
            status, words = self.command()
            self.assertEqual(status, 1)
            self.assertEqual(words, 'Stop the engine first: adt engine stop\n')
            self.assertEqual(self.lock.read_bytes(), original)
        self.assertFalse(self.calls)

    def test_report_path_mismatch_line(self):
        self.raise_item(report_path=self.folder / 'some-other-report.txt')
        self.journal.checkpoint('restore-done', True)
        self.assertEqual(self.command(), (1, f'The report for job {JOB} cannot be read; nothing changed.\n'))
        self.assertFalse(self.calls)

    def test_busy_store_lines(self):
        with store_layout.IncumbentGuard.acquire(self.root) as guard:
            self.assertEqual(self.command(), (1, 'Another process is using the store. Try again.\n'))
            lifecycle_lock.write_record(guard._lock_fd, lifecycle_lock.HolderRecord(os.getpid(), 'adt store other'))
            self.assertEqual(self.command(), (1, 'adt store other is using the store.\n'))
        self.assertFalse(self.calls)

    def test_cannot_confirm_in_missing_store_line(self):
        self.root = self.root / 'no-store'
        self.assertEqual(self.command(), (1, f'Cannot confirm the report in store {self.root}.\n'))
        self.assertFalse(self.calls)

    def test_done_without_raise_does_not_prompt(self):
        self.journal.checkpoint('restore-done', True)
        self.assertEqual(self.command(),
                         (1, f'Job {JOB} has not finished; there is no report to confirm.\n'))
        self.assertFalse(self.calls)

    def test_store_group_registers_only_the_offline_slice(self):
        from relay_engine import store_cli

        out = io.StringIO()
        with redirect_stdout(out):
            status = adt_cli.main(['store', '--help'], groups=(store_cli.store_group(self.passed),))
        self.assertEqual(status, 0)
        help_text = out.getvalue()
        self.assertIn('{confirm-report,migrate,unmark}', help_text)
        for term in ('sqlite', 'database', 'ledger'):
            self.assertNotIn(term, help_text.lower())

    def test_kill_line_by_holder(self):
        self.assertEqual(store_backup.kill_line('adt store confirm-report', 4242),
                         'If it never finishes, you can end it with: kill 4242. '
                         'Whatever it had already finished stays done.')
        self.assertIsNone(store_backup.kill_line('engine', 4242))


class TestMigrationCommands(unittest.TestCase):
    def setUp(self):
        from relay_engine.tests import test_store_migrate

        self.fixtures = test_store_migrate.StoreMigrationCopyTests()
        self.fixtures.setUp()
        self.addCleanup(self.fixtures.doCleanups)
        self.proofs = []

    def authorize(self, purpose, fields, *, store_id, act_line, show, prove):
        self.proofs.append((purpose, fields, store_id, act_line))
        return OperatorPrincipal('terminal')

    def command(self, root, *argv, answers='', require=None):
        from relay_engine import store_cli

        (root / 'api-service.lock').touch(mode=0o600, exist_ok=True)
        out = io.StringIO()
        source = io.StringIO(answers) if isinstance(answers, str) else answers
        result = store_cli.main(['migrate', *argv, '--store-root', str(root)],
                                prove=None, require=require or self.authorize,
                                stdin=source, stdout=out)
        return result, out.getvalue()

    def test_start_prints_job_and_notices(self):
        root, _, legacy = self.fixtures.fixture('start')
        status, out = self.command(root, 'start', 'fixture', str(legacy))
        self.assertEqual(status, 0, out)
        job, = (root / 'migrations').iterdir()
        self.assertEqual(self.proofs, [
            ('migrate_start', {'store_root': str(root), 'project': 'fixture',
                               'mode': 'new-project', 'roots': [str(legacy)]},
             store_layout.read_store_id(root),
             render_act_line(f'Start moving project fixture into store {root} from {legacy}')),
        ])
        for words in (job.name, str(legacy), 'governing seat', 'stop and restart on the v3 engine',
                      'Do not restart the 2.9.7 daemon'):
            self.assertIn(words, out)

    def test_start_finds_committed_manifest(self):
        from relay_engine import store_migrate

        root, turns, legacy = self.fixtures.fixture('retry')
        first = self.fixtures.start(store_migrate, root, turns, legacy)
        status, out = self.command(root, 'start', 'fixture', str(legacy))
        self.assertEqual(status, 0, out)
        self.assertIn(f'Job {first} already started moving fixture from these folders; '
                      f'continue it with adt store migrate continue {first}.', out)
        self.assertFalse(self.proofs)
        second = self.fixtures.start(store_migrate, root, turns, legacy)
        status, out = self.command(root, 'start', 'fixture', str(legacy))
        self.assertEqual(status, 1)
        self.assertIn(first, out)
        self.assertIn(second, out)
        self.assertFalse(self.proofs)
        self.assertEqual({path.name for path in (root / 'migrations').iterdir()}, {first, second})
        _, _, other = self.fixtures.fixture('another-root')
        status, out = self.command(root, 'start', 'fixture', str(other))
        self.assertEqual(status, 0, out)
        self.assertNotIn(first, out)
        self.assertNotIn(second, out)
        self.assertEqual(len(self.proofs), 1)

    def test_continue_checks_before_writing(self):
        _, root, _, legacy, job = self.fixtures._check_fixture('refusal')
        journal = root / 'migrations' / job / 'job.sqlite3'
        before = journal.read_bytes()

        def refuse(purpose, *args, **kwargs):
            self.assertEqual(purpose, 'migrate_continue')
            raise operator_terminal.OperatorCheckRefused('not_installed')

        status, out = self.command(root, 'continue', job, require=refuse)
        self.assertEqual(status, 1, out)
        self.assertIn(str(legacy), out)
        self.assertIn('copy', out)
        self.assertEqual(journal.read_bytes(), before)

    def test_migration_command_error_names_cause(self):
        from unittest.mock import patch

        for index, (failure, expected) in enumerate((
                (PermissionError(errno.EACCES, 'Permission denied', 'marker-stage'),
                 "PermissionError: [Errno 13] Permission denied: 'marker-stage'"),
                (sqlite3.OperationalError('database is locked'),
                 'OperationalError: database is locked'),
                (store_layout.LayoutFault('member-changed'),
                 'LayoutFault: member-changed'),
        )):
            with self.subTest(failure=type(failure).__name__):
                migrate, root, _, _, job = self.fixtures._cutover_fixture(f'command-error-{index}')
                before = self.fixtures.checkpoint(root, job)
                with patch.object(migrate, 'cutover', side_effect=failure) as cutover:
                    status, out = self.command(root, 'continue', job, answers='yes\n')
                cutover.assert_called_once()
                self.assertEqual(status, 1, out)
                self.assertEqual(self.fixtures.checkpoint(root, job), before)
                self.assertEqual(out.splitlines()[-1],
                                 f'Cannot continue migration in store {root} ({expected}).')

    def test_migration_rejects_invalid_returned_principals(self):
        _, root, _, _legacy, job = self.fixtures._check_fixture('invalid-principal')
        journal = root / 'migrations' / job / 'job.sqlite3'
        before = journal.read_bytes()
        for value in _invalid_terminal_returns():
            with self.subTest(value=value):
                status, words = self.command(root, 'continue', job,
                                             require=lambda *_a, **_kw: value)
                self.assertEqual(status, 1, words)
                self.assertTrue(words.endswith(_invalid_principal_line()), words)
                self.assertEqual(journal.read_bytes(), before)

    def test_continue_unresolved_stops(self):
        from unittest.mock import patch

        migrate, root, turns, legacy, job = self.fixtures._check_fixture('unresolved')
        migrate.decide(root, turns, job, {})
        # Recreate an unresolved validation independently of whether a team was answered.
        decide = migrate.decide
        with patch.object(migrate, 'decide', side_effect=lambda root, turns, job, choices:
                          decide(root, turns, job, {})), patch.object(migrate, 'cutover') as cutover:
            status, out = self.command(root, 'continue', job, answers='f\nyes\n')
            cutover.assert_not_called()
        self.assertEqual(status, 1, out)
        self.assertIn('team needs finished-or-running choice: fixture', out)
        self.assertNotIn('Type yes', out)
        self.assertEqual(self.fixtures.checkpoint(root, job)[0], 'import')
        folder = root / 'migrations' / job
        for relative in ('source', 'staging', 'report/migration.txt'):
            self.assertTrue((folder / relative).exists())
        self.assertTrue(legacy.is_dir())
        status, out = self.command(root, 'continue', job, answers='f\nno\n')
        self.assertEqual(status, 1, out)
        self.assertIn('Type yes to move fixture into v3:', out)
        self.assertEqual(self.fixtures.checkpoint(root, job)[0], 'check')

    def test_continue_one_run(self):
        from unittest.mock import patch
        from relay_engine.tests.test_store_migrate import QuietClock

        for index, confirmation in enumerate(('YES', ' yes', 'yes')):
            with self.subTest(confirmation=confirmation):
                migrate, root, turns, legacy, _ = self.fixtures._cutover_fixture(
                    f'one-{index}')
                job = self.fixtures.start(migrate, root, turns, legacy)
                self.assertEqual(self.fixtures.checkpoint(root, job)[0], 'manifest')
                self.proofs.clear()
                clock = QuietClock()
                with patch.object(migrate.time, 'sleep', clock.sleep), patch.object(
                        migrate.time, 'monotonic', clock.monotonic):
                    status, out = self.command(root, 'continue', job,
                                               answers=f'f\n{confirmation}\n')
                expected_phase = 'cutover' if confirmation == 'yes' else 'check'
                self.assertEqual(status, int(confirmation != 'yes'), out)
                self.assertEqual(self.fixtures.checkpoint(root, job)[0], expected_phase)
                report = root / 'migrations' / job / 'report' / 'migration.txt'
                self.assertIn(hashlib.sha256(report.read_bytes()).hexdigest(), out)
                self.assertEqual(out.count('Team fixture: finished or still running? [f/r]'), 1)
                self.assertEqual(out.count('Type yes to move fixture into v3:'), 1)
                self.assertEqual(len(self.proofs), 1)
                self.assertEqual(self.proofs[0][:2], ('migrate_continue', {
                    'store_root': str(root), 'job': job,
                }))

    def test_continue_resumes_without_reasking(self):
        from unittest.mock import patch

        class Interrupted(BaseException):
            pass

        migrate, root, turns, legacy, job = self.fixtures._copied_import_fixture('resume', (
            ('first', 'fixture.planner', 'fixture.implementer', ('operator',), ()),
            ('second', 'fixture.implementer', 'fixture.planner', ('operator',), ('first',)),
        ), cutover=True)
        with patch.object(migrate, '_publish_report', side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.command(root, 'continue', job, answers='f\n')
        phase, data = self.fixtures.checkpoint(root, job)
        self.assertEqual(phase, 'import')
        self.assertEqual(data['decisions'], {'fixture': 'finished'})
        status, out = self.command(root, 'continue', job, answers='no\n')
        self.assertEqual(status, 1, out)
        self.assertIn('Type yes', out)
        self.assertNotIn('finished or still running', out)
        first_intent = migrate._cutover_intent

        def interrupt(*args):
            first_intent(*args)
            raise Interrupted()

        with patch.object(migrate, '_cutover_intent', side_effect=interrupt):
            with self.assertRaises(Interrupted):
                self.command(root, 'continue', job, answers='yes\n')
        status, out = self.command(root, 'continue', job)
        self.assertEqual(status, 0, out)
        self.assertNotIn('Type yes', out)
        self.assertNotIn('finished or still running', out)
        self.assertEqual(self.fixtures.checkpoint(root, job)[0], 'cutover')

    def test_continue_eof_at_team_prompt(self):
        from unittest.mock import patch

        class OnceEOF(io.StringIO):
            finished = False

            def readline(self, *args):
                if self.finished:
                    raise AssertionError('read again after EOF')
                line = super().readline(*args)
                self.finished = line == ''
                return line

        migrate, root, turns, legacy, job = self.fixtures._copied_import_fixture('eof', (
            ('first', 'aa.planner', 'aa.implementer', ('operator',), ()),
            ('second', 'zz.planner', 'zz.implementer', ('operator',), ()),
        ))
        migrate.import_staging(root, turns, job)
        journal = root / 'migrations' / job / 'job.sqlite3'
        before = journal.read_bytes()
        with patch.object(migrate, 'decide') as decide, patch.object(migrate, 'cutover') as cutover:
            status, out = self.command(root, 'continue', job, answers=OnceEOF('\nf\n'))
            decide.assert_not_called()
            cutover.assert_not_called()
        self.assertEqual(status, 1, out)
        self.assertEqual(out.count('Team aa:'), 2)
        self.assertEqual(out.count('Team zz:'), 1)
        self.assertNotIn('Type yes', out)
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual((root / 'api-service.lock').read_bytes(), b'')

    def test_library_refusals_print_lines(self):
        from unittest.mock import patch

        migrate, root, _, _, job = self.fixtures._cutover_fixture('refusal-lines')
        for error, line in (
            (store_backup.JobsBusy(), 'Another job is starting; try again.'),
            (store_backup.JobsLockError('ENOLCK'),
             "The store's job lock could not be taken (ENOLCK). Nothing changed."),
            (migrate.RestoreOpen(JOB),
             f'Job {JOB}: this job is not finished: restart the engine to finish it, '
             'or abandon it if it has stopped for you.'),
        ):
            with self.subTest(error=type(error).__name__):
                with patch.object(migrate, 'cutover', side_effect=error):
                    status, out = self.command(root, 'continue', job, answers='yes\n')
                self.assertEqual(status, 1, out)
                self.assertEqual(out.splitlines()[-1], line)
                self.assertEqual((root / 'api-service.lock').read_bytes(), b'')

    def test_cancel_refuses_running_store(self):
        from unittest.mock import patch

        migrate, root, _, _, job = self.fixtures._cancel_cutover('cancel-running-store')
        rows = self.fixtures._migration_journal_rows(root, job)
        (root / 'api-service.lock').touch(mode=0o600, exist_ok=True)
        with store_layout.IncumbentGuard.acquire(root) as guard:
            lifecycle_lock.write_record(guard._lock_fd, lifecycle_lock.HolderRecord(os.getpid(), 'engine'))
            lock = root / 'api-service.lock'
            record = lock.read_bytes()
            with patch.object(migrate, 'cancel') as cancel:
                status, out = self.command(root, 'cancel', job)
            cancel.assert_not_called()
            self.assertEqual((status, out), (1, 'Stop the engine first: adt engine stop\n'))
            self.assertEqual(lock.read_bytes(), record)
        self.assertEqual(self.fixtures._migration_journal_rows(root, job), rows)

    def test_migration_refusals_are_named_lines(self):
        from unittest.mock import patch
        from relay_engine import store_cli

        migrate, root, _, legacy, job = self.fixtures._cutover_fixture('s18-named-refusal')
        cases = (
            (('start', 'fixture', str(legacy), str(legacy)), {},
             'Migration needs unique legacy root paths without "..".'),
            (('continue', job), {'job_state': (None, None, False)},
             f'Migration {job} has no committed manifest.'),
            (('undo', job), {'job_state': ('check', {}, False)},
             'Undo requires a completed cutover, not check.'),
        )
        for argv, traps, expected in cases:
            with self.subTest(argv=argv):
                state = traps.get('job_state')
                if state is None:
                    status, out = self.command(root, *argv)
                else:
                    with patch.object(store_cli, '_job_state', return_value=state):
                        status, out = self.command(root, *argv)
                self.assertEqual(status, 1, out)
                self.assertEqual(out.splitlines()[-1], expected)
        f = self.fixtures._cancel_cutover('s18-step-state', 'move', after=True)
        migrate, root, _, legacy, job = f
        path = legacy / 'ledger.db'
        expected = {str(path): {'sha256': 'a' * 64}}
        observed = {str(path): {'sha256': 'b' * 64}}
        for typ in (store_steps.StepStateUnknown, store_steps.FenceBreach):
            with self.subTest(error=typ):
                with patch.object(migrate, 'cutover', side_effect=typ(expected, expected, observed)):
                    status, out = self.command(root, 'continue', job)
                self.assertEqual(status, 1, out)
                self.assertIn(f'Job {job} stopped for you: a step found its files in a state it did '
                              'not expect, so nothing more was changed.', out)
                self.assertNotIn('{', out)
                self.assertNotIn(typ.__name__, out)

    def test_migration_stop_prints_three_lines(self):
        from unittest.mock import patch

        for started in (True, False):
            with self.subTest(started=started):
                label = 's18-stop-moving' if started else 's18-stop-restore-alpha'
                f = self.fixtures._cancel_cutover(label, 'move', after=True)
                migrate, root, turns, legacy, job = f
                if not started:
                    turns.run(store_steps.Declared('written', {}), lambda conns:
                              store_layout.release_holds(conns['catalogue'], job))
                path = legacy / 'ledger.db'
                digest = 'c' * 64
                expected = {str(path): {'sha256': digest}}
                found = {str(path): None}
                err = store_steps.FenceBreach(expected, expected, found)
                before = self.fixtures._migration_journal_rows(root, job)
                chosen = migrate.migration_next_command(root, turns, job)
                self.assertEqual(chosen, 'cancel' if started else 'restore')
                with patch.object(migrate, 'cutover', side_effect=err):
                    status, out = self.command(root, 'continue', job, answers='yes\n')
                self.assertEqual(status, 1, out)
                stop, match, step = out.splitlines()[-3:]
                self.assertEqual(stop, f'Job {job} stopped for you: a step found its files in a '
                                 'state it did not expect, so nothing more was changed.')
                self.assertTrue(match.startswith('Expected: '), match)
                self.assertIn('. Found: ', match)
                expected_text, found_text = match.split('. Found: ')
                self.assertEqual(expected_text.count(str(path)), 1)
                self.assertIn(digest, expected_text)
                self.assertEqual(found_text.count(str(path)), 1)
                self.assertIn('absent', found_text)
                for marker in ('{', '}', 'FenceBreach', 'StepStateUnknown'):
                    self.assertNotIn(marker, '\n'.join((stop, match, step)))
                if started:
                    self.assertEqual(step, 'To put this project back as it was before the move, '
                                     f'run: adt store migrate cancel {job}')
                else:
                    self.assertIn('restore comes with the full release', step.lower())
                    self.assertNotIn('adt store restore', step)
                self.assertEqual(self.fixtures._migration_journal_rows(root, job), before)

    def test_migration_stop_past_release_retries_its_command(self):
        from unittest.mock import patch

        for action in ('continue', 'undo'):
            with self.subTest(action=action):
                f = (self.fixtures._cancel_cutover('s18-past-cutover-release', 'cutover-release',
                                                   'receipt')
                     if action == 'continue' else self.fixtures._cancel_interrupted_undo(
                         's18-past-undo-release', 'undo-release'))
                migrate, root, turns, legacy, job = f
                self.assertEqual(migrate.migration_next_command(root, turns, job), action)
                path = str(legacy / 'ledger.db')
                state = {path: None}
                method = 'cutover' if action == 'continue' else 'undo'
                with patch.object(migrate, method, side_effect=store_steps.FenceBreach(state, state, state)):
                    status, out = self.command(root, action, job)
                self.assertEqual(status, 1, out)
                step = 'Cutover' if action == 'continue' else 'Undo'
                self.assertEqual(out.splitlines()[-1], f'{step} of {job} has nearly finished; '
                                 f'run adt store migrate {action} {job} again to finish it.')

    def test_migration_stop_before_backup_line(self):
        from unittest.mock import patch

        f = self.fixtures._cancel_cutover('s18-stop-before-backup', 'cutover-backup', after=True)
        migrate, root, turns, legacy, job = f
        self.assertEqual(migrate.migration_next_command(root, turns, job), 'cancel')
        path = str(legacy / 'ledger.db')
        state = {path: None}
        with patch.object(migrate, 'cutover', side_effect=store_steps.FenceBreach(state, state, state)):
            status, out = self.command(root, 'continue', job)
        self.assertEqual(status, 1, out)
        self.assertEqual(out.splitlines()[-1], 'To put this project back as it was before the move, '
                         f'run: adt store migrate cancel {job}')

    def test_unmark_stop_line(self):
        from unittest.mock import patch
        from relay_engine import store_migrate

        _, root, _, bound, _, _, paths, _ = self.fixtures._unmark_fixture('s18-unmark-stop')
        path = str(paths[0])
        expected = {path: {'sha256': 'd' * 64}}
        found = {path: None}
        out = io.StringIO()
        with patch.object(store_migrate, 'unmark_after_restore',
                          side_effect=store_steps.StepStateUnknown(expected, expected, found)):
            status = self.unmark_command(root, bound.job_id, out)
        self.assertEqual(status, 1, out.getvalue())
        self.assertEqual(out.getvalue().splitlines()[-1], f'v3 cannot put back {path} safely, '
                         'because it was changed after the move; it is left as it is, and '
                         'nothing else was changed.')

    def test_migration_stop_names_actual_move_files(self):
        f = self.fixtures._cancel_cutover('s18-live-move-fence', 'move', after=True)
        migrate, root, turns, _, job = f
        ledger, staging, _ = self.fixtures._cancel_lanes(f)
        wal = Path(str(staging) + '-wal')
        wal.write_bytes(b'new side file')
        digest = hashlib.sha256(staging.read_bytes()).hexdigest()
        rows = self.fixtures._migration_journal_rows(root, job)

        status, out = self.command(root, 'continue', job)
        self.assertEqual(status, 1, out)
        states = out.splitlines()[-2]
        self.assertIn('. Found: ', states)
        expected, found = states.split('. Found: ')
        self.assertEqual(expected.count(str(staging) + ' '), 1)
        self.assertIn(digest, expected)
        self.assertIn(str(ledger) + ' absent', found)
        self.assertIn(str(wal) + ' could not be verified', found)
        self.assertNotIn('{', states)
        self.assertEqual(self.fixtures._migration_journal_rows(root, job), rows)

    def test_ask_preserves_literal_answer(self):
        from relay_engine import store_cli

        stdin = io.StringIO(' yes\n\n')
        stdout = io.StringIO()
        self.assertEqual(store_cli.ask('First?', stdin, stdout), ' yes')
        self.assertEqual(store_cli.ask('Second?', stdin, stdout), '')
        self.assertIsNone(store_cli.ask('Third?', stdin, stdout))
        self.assertEqual(stdout.getvalue(), 'First?\nSecond?\nThird?\n')

    def test_cancel_command_binds_operator_and_console(self):
        from unittest.mock import patch
        from relay_engine import operator_queue

        f = self.fixtures._cancel_cutover('cancel-cli-active', 'cutover-activate', 'receipt')
        migrate, root, _, _, job = f
        with patch.object(migrate, 'cancel', wraps=migrate.cancel) as cancel:
            status, out = self.command(root, 'cancel', job)
        self.assertEqual(status, 0, out)
        self.assertIn(f'Migration {job} was cancelled.', out)
        self.assertIs(cancel.call_args.kwargs['queue_step'], operator_queue.undo_step)
        self.assertIs(cancel.call_args.kwargs['blocked_error'], operator_queue.UndoBlocked)
        self.assertEqual(len(self.proofs), 1)
        self.assertEqual(self.proofs[0][:2], ('migrate_cancel', {'store_root': str(root), 'job': job}))

    def test_cancel_operator_refusal_leaves_job_unchanged(self):
        f = self.fixtures._cancel_cutover('cancel-cli-operator')
        _, root, _, _, job = f
        journal = root / 'migrations' / job / 'job.sqlite3'
        before = journal.read_bytes()

        def refuse(purpose, *args, **kwargs):
            self.assertEqual(purpose, 'migrate_cancel')
            raise operator_terminal.OperatorCheckRefused('not_installed')

        status, out = self.command(root, 'cancel', job, require=refuse)
        self.assertEqual(status, 1, out)
        self.assertEqual(journal.read_bytes(), before)

    def test_cancel_cross_project_queue_refusal_rolls_back(self):
        from relay_engine.api_principals import ServicePrincipal
        from relay_engine.operator_queue import records

        f = self.fixtures._cancel_interrupted_undo('cancel-cli-cross-project', 'undo-route',
                                                  method='intent', after=True)
        _, root, turns, legacy, job = f
        project = self.fixtures.checkpoint(root, job)[1]['project_id']
        origin = 'dddddddd-dddd-4ddd-8ddd-000000000098'
        with closing(store_layout.open_catalogue(root)) as connection, connection:
            store_layout.reserve_project(connection, origin, 'sending-project', 1)
            store_layout.activate_project(connection, origin)
            item = records.raise_item(
                connection, ServicePrincipal('xproject_transfer'), records.RaiseRequest(
                    'cross_project_permission', None, origin, {'sentence': 'Permission requested.'}, {},
                    {'relay_id': 'relay', 'body_sha256': 'a' * 64, 'receiver_project_id': project},
                    'wanted-permission'), 100,
                enabled=frozenset({'pr1', 'pr2', 'pr3', 'pr3c', 'pr4', 'pr5', 'pr6'}),
            )
        self.assertIsInstance(item, records.RaiseResult)
        journal = self.fixtures._migration_journal_rows(root, job)
        legacy_before = self.fixtures._undo_files(legacy)
        tables = ('project_routes', 'maintenance_holds', 'queue_items', 'queue_events', 'queue_highwaters')

        def catalogue():
            with closing(store_backup._offline_read(store_layout.catalogue_path(root))) as connection:
                return tuple(store_backup._rows(connection, f'SELECT * FROM {name}') for name in tables)

        snapshot = catalogue()
        status, out = self.command(root, 'cancel', job)
        self.assertEqual(status, 1, out)
        self.assertIn(item.item_id, out)
        self.assertIn(f'Settle or wait out these items, then run adt store migrate cancel {job} again.', out)
        self.assertEqual(self.fixtures._migration_journal_rows(root, job), journal)
        self.assertEqual(self.fixtures._undo_files(legacy), legacy_before)
        self.assertEqual(catalogue(), snapshot)
        self.assertEqual(self.fixtures._undo_route_state(turns, project), ('active', job))

    def test_cancel_after_cutover_release_names_continue(self):
        f = self.fixtures._cancel_cutover('cancel-cli-cutover-release',
                                          'cutover-release', 'receipt')
        _, root, _, _, job = f
        status, out = self.command(root, 'cancel', job)
        self.assertEqual(status, 1, out)
        self.assertIn(f'Cutover of {job} has nearly finished; run adt store migrate '
                      f'continue {job} again to finish it.', out)
        status, out = self.command(root, 'continue', job)
        self.assertEqual(status, 0, out)

    def test_continue_selected_before_check(self):
        from unittest.mock import patch
        from relay_engine.tests.test_store_migrate import QuietClock

        migrate, root, turns, legacy, _ = self.fixtures._cutover_fixture('select-before-check')
        job = self.fixtures.start(migrate, root, turns, legacy)
        self.assertEqual(self.fixtures.checkpoint(root, job)[0], 'manifest')
        self.assertEqual(migrate.migration_next_command(root, turns, job, action='continue'),
                         'continue')
        clock = QuietClock()
        with patch.object(migrate.time, 'sleep', clock.sleep), patch.object(
                migrate.time, 'monotonic', clock.monotonic):
            status, out = self.command(root, 'continue', job, answers='f\nyes\n')
        self.assertEqual(status, 0, out)
        self.assertEqual(self.fixtures.checkpoint(root, job)[0], 'cutover')

    def test_cancel_drift_line_names_the_changed_file(self):
        f = self.fixtures._cancel_cutover('cancel-drift-cli', 'cutover-activate')
        _, root, _, legacy, job = f
        path = legacy / '.engine.migrated-to-v3' / 'ledger.db'
        path.write_bytes(b'changed legacy ledger')
        status, out = self.command(root, 'cancel', job)
        self.assertEqual(status, 1, out)
        line = out.splitlines()[-1]
        self.assertIn(f'v3 cannot put back {legacy} safely', line)
        self.assertIn(f'contents or mode changed: {path}', line)
        self.assertTrue(line.endswith('Nothing was changed.'))

    def test_cancel_already_undone_line(self):
        f = self.fixtures._undo_fixture('cancel-undone-cli')
        migrate, root, turns, _, job = f[:5]
        self.fixtures._undo_call(migrate, root, turns, job)
        status, out = self.command(root, 'cancel', job)
        self.assertEqual(status, 1, out)
        self.assertEqual(out.splitlines()[-1], f'Migration {job} was already undone; '
                         'there is nothing to cancel.')

    def test_undo_command_binds_console_step(self):
        from unittest.mock import patch
        from relay_engine import operator_queue
        from relay_engine.api_principals import ServicePrincipal
        from relay_engine.operator_queue import records

        migrate, root, turns, legacy, job, project, _ = self.fixtures._undo_fixture('undo-blocked')
        origin = 'dddddddd-dddd-4ddd-8ddd-000000000098'
        with closing(store_layout.open_catalogue(root)) as conn, conn:
            store_layout.reserve_project(conn, origin, 'sending-project', 1)
            store_layout.activate_project(conn, origin)
            item = records.raise_item(
                conn, ServicePrincipal('xproject_transfer'), records.RaiseRequest(
                    'cross_project_permission', None, origin, {'sentence': 'Permission requested.'}, {},
                    {'relay_id': 'relay', 'body_sha256': 'a' * 64, 'receiver_project_id': project},
                    'wanted-permission'), 100,
                enabled=frozenset({'pr1', 'pr2', 'pr3', 'pr3c', 'pr4', 'pr5', 'pr6'}),
            )
            self.assertIsInstance(item, records.RaiseResult)
        before = self.fixtures._undo_files(legacy)
        tables = ('project_routes', 'maintenance_holds', 'queue_items', 'queue_events', 'queue_highwaters')
        def catalogue_snapshot():
            with closing(store_backup._offline_read(store_layout.catalogue_path(root))) as conn:
                return tuple(store_backup._rows(conn, f'SELECT * FROM {name}') for name in tables)
        catalogue = catalogue_snapshot()
        with patch.object(migrate, 'undo', wraps=migrate.undo) as undo:
            status, out = self.command(root, 'undo', job)
            self.assertIs(undo.call_args.kwargs['queue_step'], operator_queue.undo_step)
            self.assertIs(undo.call_args.kwargs['blocked_error'], operator_queue.UndoBlocked)
        self.assertEqual(status, 1, out)
        self.assertIn(item.item_id, out)
        self.assertIn('cross_project_permission', out)
        self.assertEqual(self.fixtures._undo_files(legacy), before)
        self.assertEqual(catalogue_snapshot(), catalogue)
        self.assertEqual(self.fixtures._undo_route_state(turns, project), ('active', job))

    def test_undo_prints_roots_back(self):
        migrate, root, turns, legacy, job, project, before = self.fixtures._undo_fixture(
            'undo-back', paired=True)
        status, out = self.command(root, 'undo', job)
        self.assertEqual(status, 0, out)
        self.assertEqual(self.fixtures._undo_route_state(turns, project), ('creating', job))
        for path, previous in before.items():
            self.assertIn(f'The 2.9.7 folder is back: {path}', out)
            self.assertEqual(self.fixtures._undo_files(path), previous)
        self.assertEqual(self.proofs[0][:2], ('migrate_undo', {
            'store_root': str(root), 'job': job,
        }))

    def unmark_command(self, root, job, out, *, require=None):
        from relay_engine import store_cli

        (root / 'api-service.lock').touch(mode=0o600, exist_ok=True)
        return store_cli.main(['unmark', job, '--store-root', str(root)], prove=None,
                              require=require or self.authorize, stdin=io.StringIO(), stdout=out)

    def test_unmark_prints_offer_then_checks(self):
        from unittest.mock import patch
        from relay_engine import store_migrate

        call, root, _, bound, _, _, paths, _ = self.fixtures._unmark_fixture('unmark-lapse')
        out = io.StringIO()

        def authorize(purpose, fields, **kwargs):
            self.assertIn(store_backup.UNMARK_OFFER_LINE.format(name=bound.project_name) + '\n',
                          out.getvalue())
            self.assertIn('Owner state: not-found; owner job: none', out.getvalue())
            self.assertEqual(purpose, 'unmark')
            self.assertEqual(fields, {'store_root': str(root), 'job': bound.job_id,
                                      'project': bound.project_name, 'store_id': bound.store_id,
                                      'route_state': bound.route_state, 'owner_job': bound.owner_job})
            return self.authorize(purpose, fields, **kwargs)

        lapse = store_migrate.UnmarkResult(True, bound.store_id, 'active', JOB, 'route changed')
        before = [self.fixtures._unmark_inventory(path / '.engine') for path in paths]
        with patch.object(store_migrate, 'unmark_after_restore', return_value=lapse) as perform:
            self.assertEqual(self.unmark_command(root, bound.job_id, out, require=authorize), 1,
                             out.getvalue())
            self.assertEqual(perform.call_args.args[2], bound)
        self.assertIn(f'Owner state: active; owner job: {JOB}', out.getvalue())
        self.assertEqual([self.fixtures._unmark_inventory(path / '.engine') for path in paths], before)

    def test_undo_and_unmark_check_before_writing(self):
        from unittest.mock import patch

        def refuse(*args, **kwargs):
            raise operator_terminal.OperatorCheckRefused('not_installed')

        migrate, root, _, _, job, _, _ = self.fixtures._undo_fixture('undo-proof')
        journal = root / 'migrations' / job / 'job.sqlite3'
        before = journal.read_bytes()
        with patch.object(migrate, 'undo') as undo:
            status, out = self.command(root, 'undo', job, require=refuse)
            self.assertEqual(status, 1, out)
            undo.assert_not_called()
        self.assertEqual(journal.read_bytes(), before)

        _, root, _, bound, _, _, paths, _ = self.fixtures._unmark_fixture('unmark-proof')
        migrations = tuple((root / 'migrations').iterdir())
        before = [self.fixtures._unmark_inventory(path / '.engine') for path in paths]
        out = io.StringIO()
        with patch.object(migrate, 'unmark_after_restore') as unmark:
            self.assertEqual(self.unmark_command(root, bound.job_id, out, require=refuse), 1,
                             out.getvalue())
            unmark.assert_not_called()
        self.assertEqual(tuple((root / 'migrations').iterdir()), migrations)
        self.assertEqual([self.fixtures._unmark_inventory(path / '.engine') for path in paths], before)

    def test_unmark_reopens_legacy_roots(self):
        _, root, turns, bound, _, _, paths, preimages = self.fixtures._unmark_fixture('unmark-real')
        before = set((root / 'migrations').iterdir())
        out = io.StringIO()
        self.assertEqual(self.unmark_command(root, bound.job_id, out), 0, out.getvalue())
        jobs = set((root / 'migrations').iterdir()) - before
        self.assertEqual(len(jobs), 1)
        for path, expected in zip(paths, preimages, strict=True):
            actual = self.fixtures._undo_files(path / '.engine')
            self.assertEqual(actual, expected)
        self.assertEqual(store_layout.read_store_id(root), bound.store_id)
        out = io.StringIO()
        self.assertEqual(self.unmark_command(root, bound.job_id, out), 0, out.getvalue())
        self.assertEqual(set((root / 'migrations').iterdir()), before | jobs)

    def test_main_injects_the_one_argument_proof(self):
        from relay_engine import store_cli

        root, _, legacy = self.fixtures.fixture('injected-proof')
        (root / 'api-service.lock').touch(mode=0o600)
        trace = []

        def sign(message):
            trace.append(message)
            return b'fixture-proof'

        def authorize(purpose, fields, *, prove, **kwargs):
            self.assertEqual(prove(b'scoped act'), b'fixture-proof')
            return self.authorize(purpose, fields, prove=prove, **kwargs)

        out = io.StringIO()
        status = store_cli.main(['migrate', 'start', 'fixture', str(legacy), '--store-root', str(root)],
                                prove=sign, require=authorize, stdin=io.StringIO(), stdout=out)
        self.assertEqual(status, 0, out.getvalue())
        self.assertEqual(trace, [b'scoped act'])
