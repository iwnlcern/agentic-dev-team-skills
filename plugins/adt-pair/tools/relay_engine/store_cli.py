"""Offline Store commands for the installed adt entry point."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
import sys
import time

from relay_engine import (
    adt_cli, approval_seal, approvals, client, lifecycle_lock, operator_queue, store_backup,
    store_items, store_layout, store_migrate, store_steps, strings, submit,
)
from relay_engine.adt_cli import CommandGroup
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.operator_check_words import describe_act, refusal_line, render_act_line
from relay_engine.operator_terminal import OperatorCheckRefused, require_operator


_CONFIRM = 'adt store confirm-report'
_AWAIT = 'report_awaiting_confirmation'
field = strings.terminal_field


class StoreBusy(Exception):
    def __init__(self, record):
        self.record = record
        super().__init__('store-locked')


@contextmanager
def held_store(root, holder):
    # Take the same checked lock as a service start, without admitting or
    # starting a service. An awaiting report intentionally leaves work held.
    try:
        guard = store_layout.IncumbentGuard.acquire(root)
    except store_layout.LayoutFault as error:
        if error.cause != 'store-locked':
            raise
        try:
            record = lifecycle_lock.read_record(Path(root) / store_layout._INCUMBENT_LOCK)
        except OSError:
            record = None
        raise StoreBusy(record) from None
    with guard:
        try:
            lifecycle_lock.write_record(guard._lock_fd, lifecycle_lock.HolderRecord(os.getpid(), holder))
            yield guard
        finally:
            lifecycle_lock.clear_record(guard._lock_fd)


def _read_await(conn, job):
    return store_items.find_raise(conn, kind=_AWAIT, subject=job, project_id=None)


def _finished(root, folder):
    _, last = store_backup._probe_restore(root, folder)
    return last == [('restore-done',)]


def _report_digest(path, root):
    store_backup._ordinary_file(path, root)
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(fd, 'rb') as file:
        store_layout._owned_inode(os.fstat(file.fileno()))
        return hashlib.file_digest(file, 'sha256').hexdigest()



def _require_terminal_principal(principal):
    if type(principal) is not OperatorPrincipal or principal.surface != 'terminal':
        raise OperatorCheckRefused('invalid_principal')


def _confirm_report(root, job, confirm, guard, stdout):
    folder = root / 'recovery' / job
    path = folder / store_backup.REPORT_FILE
    catalogue = store_layout.catalogue_path(root)
    if not _finished(root, folder):
        strings.emit('stdout', 'store-report-unfinished', job=job, output=stdout)
        return 1
    store_backup._ordinary_file(catalogue, root)
    with closing(store_backup._offline_read(catalogue)) as cat:
        item = _read_await(cat, job)
    if item is None:
        strings.emit('stdout', 'store-report-unfinished', job=job, output=stdout)
        return 1
    if item.end_id is not None:
        strings.emit('stdout', 'store-report-confirmed-already', job=job, output=stdout)
        return 0
    if item.fields.get('report_path') != str(path):
        strings.emit('stdout', 'store-report-unreadable', job=job, output=stdout)
        return 1
    digest = _report_digest(path, root)
    store_id = store_layout.read_store_id(root)
    strings.emit('stdout', 'store-confirm-report-path', job=job, path=field(path), output=stdout)
    strings.emit('stdout', 'store-report-sha256', digest=digest, output=stdout)
    principal = confirm('report_confirmation',
                        {'store_root': str(root), 'job': job, 'report_sha256': digest},
                        store_id=store_id)
    _require_terminal_principal(principal)
    guard._check_lock()
    store_backup._ordinary_file(catalogue, root)
    with closing(store_layout.open_catalogue(root)) as cat, cat:
        cat.execute('BEGIN IMMEDIATE').close()
        if not _finished(root, folder) or (current := _read_await(cat, job)) is None:
            strings.emit('stdout', 'store-report-unfinished', job=job, output=stdout)
            return 1
        observed = store_backup._rows(cat, 'SELECT store_id FROM catalogue_identity WHERE id=1')
        try:
            unchanged = _report_digest(path, root) == digest
        except (OSError, ValueError, store_layout.LayoutFault):
            unchanged = False
        if (not unchanged or current.fields.get('report_path') != str(path)
                or current.fields.get('report_sha256') != digest or current.id != item.id
                or observed != [(store_id,)]):
            strings.emit('stdout', 'store-report-changed', job=job, output=stdout)
            return 1
        if current.end_id is not None:
            strings.emit('stdout', 'store-report-confirmed-already', job=job, output=stdout)
            return 0
        guard._check_lock()
        store_items.write_end(cat, raise_id=current.id, at_ms=time.time_ns() // 1_000_000,
                              fields={'report_sha256': digest, 'principal': principal.surface})
    strings.emit('stdout', 'store-report-confirmed', job=job, output=stdout)
    return 0


def _show_busy(record, stdout):
    if record is None:
        strings.emit('stdout', 'store-other-process', output=stdout)
    elif record.holder == 'engine' or record.holder.startswith('adt engine '):
        strings.emit('stdout', 'store-engine-running', output=stdout)
    else:
        strings.emit('stdout', 'store-holder-running', holder=field(record.holder), output=stdout)
        line = store_backup.kill_line(record.holder, record.pid)
        if line is not None:
            strings.emit('stdout', 'store-remedy', line=line, output=stdout)


def _show_report(lines, stdout):
    for line in lines:
        strings.emit('stdout', 'store-migration-report-line', line=field(line), output=stdout)


def _command_root(given):
    return store_layout.resolve_root(store_layout.production_root() if given is None else given)


def _run(args, confirm, stdout):
    try:
        job = store_layout._canonical_job(args.job)
    except ValueError:
        strings.emit('stdout', 'store-job-invalid', job=repr(args.job), output=stdout)
        return 2
    root = _command_root(args.store_root)
    try:
        with held_store(root, _CONFIRM) as guard:
            return _confirm_report(root, job, confirm, guard, stdout)
    except StoreBusy as error:
        _show_busy(error.record, stdout)
    except OperatorCheckRefused as error:
        strings.emit('stdout', 'store-operator-refusal', line=refusal_line(error), output=stdout)
    except (OSError, ValueError, sqlite3.Error, store_layout.LayoutFault):
        strings.emit('stdout', 'store-confirm-unavailable', root=field(root), output=stdout)
    return 1


def store_group(confirm, *, prove=None, require=require_operator,
                stdin=None, stdout=None) -> CommandGroup:
    def build(commands):
        store = commands.add_parser('store')
        nested = store.add_subparsers(dest='store_command', required=True)
        command = nested.add_parser('confirm-report', help='Confirm that you read a restore report')
        command.add_argument('job', metavar='JOB')
        command.add_argument('--store-root', default=None, metavar='PATH')
        command.set_defaults(handler=lambda args: _run(args, confirm, stdout))

        migrate = nested.add_parser('migrate', help='Move a project into this store')
        actions = migrate.add_subparsers(dest='migration_command', required=True)
        start = actions.add_parser('start', help='Record the project and its 2.9.7 roots')
        start.add_argument('project', metavar='PROJECT')
        start.add_argument('roots', metavar='ROOT', nargs='+')
        start.add_argument('--takeover', action='store_true')
        resume = actions.add_parser('continue', help='Continue a migration')
        resume.add_argument('job', metavar='JOB')
        resume.add_argument('--seal-root', metavar='PATH')
        undo = actions.add_parser('undo', help='Put the project back before its first v3 write')
        undo.add_argument('job', metavar='JOB')
        cancel = actions.add_parser('cancel', help='Put back a stopped project migration')
        cancel.add_argument('job', metavar='JOB')
        unmark = nested.add_parser('unmark', help='Put back 2.9.7 folders after a store restore')
        unmark.add_argument('job', metavar='JOB')
        for action in (start, resume, undo, cancel, unmark):
            action.add_argument('--store-root', default=None, metavar='PATH')
            action.set_defaults(handler=lambda args: _run_migration(
                args, require=require, prove=prove, stdin=sys.stdin if stdin is None else stdin,
                stdout=stdout))

    return CommandGroup('store', build)


def _terminal_check(require, prove, stdout, purpose, fields, store_id, act_line):
    return require(purpose, fields, store_id=store_id, act_line=act_line,
                   show=lambda line: strings.emit('stdout', 'store-checked-act', line=line, output=stdout),
                   prove=None if prove is None else lambda message: prove(message, act_line))


def main(argv, *, prove, require=require_operator, stdin=None, stdout=None):
    """Run with an injected byte-to-byte proof and terminal streams."""
    terminal_prove = None if prove is None else lambda message, _act_line: prove(message)

    def confirm(purpose, fields, *, store_id):
        return _terminal_check(require, terminal_prove, stdout, purpose, fields, store_id,
                               describe_act(purpose, fields))

    return adt_cli.main(['store', *argv], groups=(
        store_group(confirm, prove=terminal_prove, require=require, stdin=stdin, stdout=stdout),
    ))


def ask(prompt: str, stdin, stdout) -> str | None:
    strings.emit('stdout', 'store-prompt', prompt=field(prompt), output=stdout)
    line = stdin.readline()
    return line.removesuffix('\n') if line else None


@contextmanager
def _job_read(root, job):
    journal_path = store_migrate._job_path(root, job) / 'job.sqlite3'
    store_backup._ordinary_file(journal_path, root)
    with closing(store_backup._offline_read(journal_path)) as conn:
        yield conn


def _job_state(root, job):
    with _job_read(root, job) as conn:
        checkpoint = store_steps.Journal(conn).last_checkpoint()
        if checkpoint is None:
            return None, None, False
        phase, data = checkpoint
        if phase.startswith('unmark-'):
            # Unmark has its own journal shapes and is not a migration start.
            return phase, None, False
        started = store_layout._row(
            conn, "SELECT 1 FROM intents WHERE step LIKE 'cutover-%' OR step='move' "
            "OR step LIKE 'marker-%' LIMIT 1",
        ) is not None
    if data.get('job_id') != job:
        raise strings.named_refusal(
            ValueError(f'The journal does not belong to migration {job}.'),
            'store-migration-refusal-cli-other-job', job=job,
        )
    return phase, data, started


def find_started(root, manifest: store_migrate.MigrationManifest) -> tuple[str, ...]:
    """Find committed manifest-only jobs for precisely this legacy selection."""
    root = store_layout.resolve_root(root)
    identity = store_layout.read_store_id(root)
    expected = {str(Path(path).absolute()) for path in manifest.roots}
    migrations = root / 'migrations'
    try:
        # Check the directory itself, including when it contains no jobs.
        store_backup._restore_parents(migrations / 'job.sqlite3', root)
    except FileNotFoundError:
        return ()
    jobs = []
    for candidate in sorted(migrations.iterdir()):
        try:
            job = store_layout._canonical_job(candidate.name)
        except ValueError:
            continue
        try:
            phase, data, _ = _job_state(root, job)
        except FileNotFoundError:
            # A stop before the manifest commit can leave a job directory.
            continue
        if (phase == 'manifest' and data['store_id'] == identity
                and data['mode'] == manifest.mode and data['project_name'] == manifest.project_name
                and {item['path'] for item in data['roots']} == expected):
            jobs.append(job)
    return tuple(jobs)


def _legacy_running(path):
    # Same read-only status operation as the 2.9.7 relay status command.
    try:
        client.request(path, 'status', {}, timeout=10.0)
    except client.RemoteError as error:
        if error.code == 'E-DAEMON-DOWN':
            return False
        raise
    return True


def _start(root, args, turns, check, stdout):
    roots = [str(Path(path).absolute()) for path in args.roots]
    mode = 'takeover' if args.takeover else 'new-project'
    name = args.project
    if len(roots) != len(set(roots)) or any('..' in Path(path).parts for path in roots):
        raise strings.named_refusal(
            ValueError('Migration needs unique legacy root paths without "..".'),
            'store-migration-refusal-cli-roots',
        )
    manifest = store_migrate.MigrationManifest(mode, name, tuple(Path(path) for path in roots))
    matches = find_started(root, manifest)
    if len(matches) > 1:
        strings.emit('stdout', 'store-migration-duplicates', output=stdout)
        for job in matches:
            strings.emit('stdout', 'store-migration-id', job=job, output=stdout)
        return 1
    if matches:
        job, = matches
        if _production_store(root):
            strings.emit('stdout', 'store-started-already', job=job, project=field(name), output=stdout)
        else:
            strings.emit('stdout', 'store-started-already-isolated', job=job, project=field(name),
                         output=stdout)
            _show_continue(root, job, stdout)
    else:
        strings.emit('stdout', 'store-path', root=field(root), output=stdout)
        strings.emit('stdout', 'store-project', project=field(name), output=stdout)
        for path in roots:
            strings.emit('stdout', 'store-legacy-folder', path=field(path), output=stdout)
        check('migrate_start', {'store_root': str(root), 'mode': mode, 'project': name, 'roots': roots},
              f'Start moving project {name} into store {root} from {", ".join(roots)}',
              store_layout.read_store_id(root))
        try:
            job = store_migrate.start(root, turns, manifest, time.time_ns() // 1_000_000)
        except store_layout.NameTaken as error:
            strings.emit_refusal(strings.named_refusal(
                error, 'store-migration-refusal-start-name', project=name), output=stdout)
            return 1
        except store_layout.HoldConflict as error:
            strings.emit_refusal(strings.named_refusal(
                error, 'store-migration-refusal-start-hold', job=error.holder_job_id), output=stdout)
            return 1
        except store_layout.ReservationChanged as error:
            strings.emit_refusal(strings.named_refusal(
                error, 'store-migration-refusal-start-reservation', project=name), output=stdout)
            return 1
        strings.emit('stdout', 'store-started', job=job, project=field(name), output=stdout)
    for path in roots:
        strings.emit('stdout', 'store-start-notice', path=field(path), output=stdout)
    return 0


def _resume(root, job, turns, check, stdin, stdout, *, seal_root):
    phase, data, cutover_started = _job_state(root, job)
    if phase == 'cancel':
        raise store_migrate.CancelRefused('already-cancelled', job=job)
    if data is None:
        raise strings.named_refusal(
            ValueError(f'Migration {job} has no committed manifest.'),
            'store-migration-refusal-cli-no-manifest', job=job,
        )
    store_id = store_layout.read_store_id(root)
    if data['store_id'] != store_id:
        raise strings.named_refusal(
            store_migrate.JobOrphaned(f'Store changed for migration {job}'),
            'store-migration-refusal-orphan', job=job,
        )
    name = data['project_name']
    strings.emit('stdout', 'store-project', project=field(name), output=stdout)
    for item in data['roots']:
        strings.emit('stdout', 'store-legacy-folder', path=field(item['path']), output=stdout)
    strings.emit('stdout', 'store-migration-phase', phase=field(phase), output=stdout)
    check('migrate_continue', {'store_root': str(root), 'job': job, 'seal_root': str(seal_root)},
          f'Move project {name} (job {job}) into store {root}: its final 2.9.7 notices are filed; '
          "copy, import and check it, take each team's answer, and move it after a typed yes; "
          f'use seal root {seal_root}',
          store_id)

    if phase == 'manifest':
        store_migrate.quiet(root, turns, job, _legacy_running)
        phase = 'quiet'
    if phase == 'quiet':
        store_migrate.copy(root, turns, job)
        phase = 'copy'

    already_validated = phase == 'check'
    if phase in ('copy', 'import'):
        report = store_migrate.import_staging(root, turns, job)
        _show_report(report.lines(), stdout)
        choices = dict(data.get('decisions', {}))
        decisions = {'f': 'finished', 'r': 'running'}
        for team in report.identities.instances:
            if team.level == 'master' or team.name in choices:
                continue
            while True:
                answer = ask(strings.render('store-migration-team-prompt', team=field(team.name)),
                             stdin, stdout)
                if answer is None:
                    return 1
                if answer in decisions:
                    choices[team.name] = decisions[answer]
                    break
        report = store_migrate.decide(root, turns, job, choices)
        _show_report(report.lines(), stdout)
        if report.unresolved():
            return 1
        phase = 'check'
    elif phase not in ('check', 'cutover'):
        raise strings.named_refusal(
            ValueError(f'Migration {job} cannot continue from {phase}.'),
            'store-migration-refusal-cli-continue-phase', job=job, phase=phase,
        )

    if phase == 'check':
        if not cutover_started:
            folder = store_migrate._job_path(root, job)
            report_path = folder / 'report' / 'migration.txt'
            digest = _report_digest(report_path, root)
            if already_validated:
                report = store_migrate.import_staging(root, turns, job)
                lines = report.lines()
                rendered = '\n'.join(lines) + '\n'
                if report.unresolved() or hashlib.sha256(rendered.encode('utf-8')).hexdigest() != digest:
                    raise strings.named_refusal(
                        ValueError(f'The report for job {job} does not match the validated report.'),
                        'store-migration-refusal-cli-report-mismatch', job=job,
                    )
                _show_report(lines, stdout)
            strings.emit('stdout', 'store-migration-report-path', path=field(report_path), output=stdout)
            strings.emit('stdout', 'store-report-sha256', digest=digest, output=stdout)
            if ask(strings.render('store-migration-yes-prompt', project=field(name)), stdin, stdout) != 'yes':
                return 1
            if _report_digest(report_path, root) != digest:
                raise strings.named_refusal(
                    ValueError(f'The report for job {job} changed since it was shown.'),
                    'store-migration-refusal-cli-report-changed', job=job,
                )
        store_migrate.cutover(root, turns, job, time.time_ns() // 1_000_000, seal_root=seal_root)
    strings.emit('stdout', 'store-migration-served', project=field(name), output=stdout)
    strings.emit('stdout', 'store-migration-undo-advice', job=job, output=stdout)
    return 0


def _cancel(root, job, turns, check, stdout):
    try:
        _phase, data, _started = _job_state(root, job)
    except (FileNotFoundError, ValueError, sqlite3.OperationalError, store_layout.LayoutFault) as error:
        raise store_migrate.CancelRefused('no-job', job=job) from error
    if data is None:
        raise store_migrate.CancelRefused('no-job', job=job)
    store_id = store_layout.read_store_id(root)
    if data['store_id'] != store_id:
        raise strings.named_refusal(
            store_migrate.JobOrphaned(f'Store changed for migration {job}'),
            'store-migration-refusal-orphan', job=job,
        )
    check('migrate_cancel', {'store_root': str(root), 'job': job},
          f'Cancel the stopped migration of project {data["project_name"]} (job {job}) in store {root}',
          store_id)
    result = store_migrate.cancel(root, turns, job, queue_step=operator_queue.undo_step,
                                  blocked_error=operator_queue.UndoBlocked,
                                  now_ms=time.time_ns() // 1_000_000)
    strings.emit('stdout', 'store-cancel-done', job=field(result.job_id),
                 project=field(result.project_name), folder=field(result.folder), output=stdout)
    return 0


_CANCEL_SOURCE_REASONS = {
    'not an ordinary file': 'store-cancel-source-not-file',
    'owned by another user': 'store-cancel-source-other-owner',
    'a destination name is already taken': 'store-cancel-source-destination-taken',
    'different file system': 'store-cancel-source-filesystem',
}


def _cancel_refusal(error, stdout, *, command_job, root):
    for item in error.details.get('items', ()):
        strings.emit('stdout', 'store-undo-blocker', item=field(item.item_id), kind=field(item.kind),
                     state=field(item.state), names_as=field(item.names_as), output=stdout)
    details = {key: field(value) for key, value in error.details.items()
               if key not in ('detail', 'why')}
    job = details.get('job')
    match error.reason:
        case 'no-job':
            strings.emit('stdout', 'store-cancel-no-job', job=job, output=stdout)
        case 'not-started':
            strings.emit('stdout', 'store-cancel-not-started', job=job, output=stdout)
        case 'finished-cutover':
            strings.emit('stdout', 'store-cancel-finished-cutover', job=job, output=stdout)
        case 'already-cancelled':
            strings.emit('stdout', 'store-cancel-already', job=job, output=stdout)
        case 'already-undone':
            strings.emit('stdout', 'store-cancel-already-undone', job=job, output=stdout)
        case 'cancel-in-progress':
            strings.emit('stdout', 'store-cancel-in-progress', job=job, output=stdout)
        case 'first-v3-write':
            strings.emit('stdout', 'store-cancel-first-write', project=details['project'], output=stdout)
            strings.emit('stdout', 'store-migration-stop-restore-alpha', output=stdout)
        case 'root-drift':
            strings.emit('stdout', 'store-cancel-root-drift', path=details['path'],
                         detail=strings.refusal_text(error.__cause__, 'store-cancel-root-unverified'),
                         output=stdout)
            if store_migrate._cancel_root_next_command(error) == 'restore':
                strings.emit('stdout', 'store-migration-stop-restore-alpha', output=stdout)
            else:
                strings.emit('stdout', 'store-cancel-root-retry', job=command_job, output=stdout)
        case 'queue-blocked':
            strings.emit('stdout', 'store-cancel-queue', job=job, output=stdout)
        case 'other-hold':
            strings.emit('stdout', 'store-cancel-hold', job=job, other=details['other'],
                         scope=details['scope'], output=stdout)
        case 'unsafe-source':
            if isinstance(error.__cause__, PermissionError):
                fallback = 'store-cancel-source-permission'
            else:
                fallback = _CANCEL_SOURCE_REASONS.get(error.details['why'], 'store-cancel-source-unverified')
            strings.emit('stdout', 'store-cancel-unsafe-source', path=details['path'],
                         why=strings.refusal_text(error.__cause__, fallback), output=stdout)
        case 'unsafe-state':
            strings.emit('stdout', 'store-cancel-unsafe-state', job=job, output=stdout)
        case 'undo-release':
            strings.emit('stdout', 'store-cancel-undo-release', job=job, output=stdout)
        case 'cutover-release':
            _show_continue(root, job, stdout, past_release=True)
        case _:
            raise error


def _undo(root, job, turns, check, stdout):
    phase, data, _ = _job_state(root, job)
    if phase == 'cancel':
        raise store_migrate.CancelRefused('already-cancelled', job=job)
    if phase not in ('cutover', 'undo'):
        raise strings.named_refusal(
            ValueError(f'Undo requires a completed cutover, not {phase}.'),
            'store-migration-refusal-undo-phase', phase=phase,
        )
    store_id = store_layout.read_store_id(root)
    if data['store_id'] != store_id:
        raise strings.named_refusal(
            store_migrate.JobOrphaned(f'Store changed for migration {job}'),
            'store-migration-refusal-orphan', job=job,
        )
    name = data['project_name']
    for item in data['roots']:
        strings.emit('stdout', 'store-legacy-folder', path=field(item['path']), output=stdout)
    check('migrate_undo', {'store_root': str(root), 'job': job},
          f'Undo the move of project {name} (job {job}) in store {root}', store_id)
    try:
        result = store_migrate.undo(root, turns, job, queue_step=operator_queue.undo_step,
                                    blocked_error=operator_queue.UndoBlocked,
                                    now_ms=time.time_ns() // 1_000_000)
    except store_migrate.UndoRefused as error:
        if error.reason == 'queue-blocked':
            for item in error.items:
                strings.emit('stdout', 'store-undo-blocker', item=field(item.item_id), kind=field(item.kind),
                             state=field(item.state), names_as=field(item.names_as), output=stdout)
        else:
            for kind in error.items:
                strings.emit('stdout', 'store-undo-first-write', kind=field(kind), output=stdout)
            strings.emit('stdout', 'store-migration-stop-restore-alpha', output=stdout)
        return 1
    for path in result.restored_roots:
        strings.emit('stdout', 'store-undo-root-back', path=field(path), output=stdout)
    return 0


def _unmark_offer(root, job, store_id):
    recovery = root / 'recovery'
    try:
        store_backup._restore_parents(recovery / 'job.sqlite3', root)
    except FileNotFoundError:
        return None
    offers = []
    for folder in sorted(recovery.iterdir()):
        try:
            store_layout._canonical_job(folder.name)
        except ValueError:
            continue
        records, last = store_backup._probe_restore(root, folder)
        report = records.get('restore-report')
        if last != [('restore-done',)] or report is None or report['new_store_id'] != store_id:
            continue
        offers.extend(row for row in report['moved_jobs'] if
                      row['job_id'] == job and row['state'] == 'journal' and row['marked_roots'])
    if len(offers) > 1:
        raise strings.named_refusal(
            ValueError(f'More than one completed restore offers to put back the folders for job {job}.'),
            'store-migration-refusal-cli-offers', job=job,
        )
    return offers[0] if offers else None


def _prior_unmark(root, confirmation):
    jobs = []
    for folder in sorted((root / 'migrations').iterdir()):
        try:
            job_id = store_layout._canonical_job(folder.name)
        except ValueError:
            continue
        try:
            with _job_read(root, job_id) as conn:
                row = store_layout._row(conn, "SELECT data FROM checkpoints WHERE phase='unmark-confirmation'")
                if row is not None and json.loads(row[0]) == vars(confirmation):
                    jobs.append(job_id)
        except FileNotFoundError:
            continue
    if len(jobs) > 1:
        raise strings.named_refusal(
            ValueError(f'More than one unmark job has the same confirmation for {confirmation.job_id}.'),
            'store-migration-refusal-cli-unmark-jobs', job=confirmation.job_id,
        )
    return jobs[0] if jobs else None


def _show_owner(store_id, state, owner, stdout):
    strings.emit('stdout', 'store-unmark-owner', state=field(state or 'unknown'),
                 owner=field(owner or 'none'), output=stdout)
    if store_id is not None:
        strings.emit('stdout', 'store-unmark-identity', store_id=field(store_id), output=stdout)


def _unmark(root, job, turns, check, stdout):
    store_id = store_layout.read_store_id(root)
    offer = _unmark_offer(root, job, store_id)
    if offer is None:
        strings.emit('stdout', 'store-unmark-no-offer', job=job, output=stdout)
        return 1
    name = offer['project_name']
    _, source, _ = _job_state(root, job)
    if source is None or source['project_name'] != name or source['store_id'] == store_id:
        raise strings.named_refusal(
            ValueError(f'The restore offer for {job} no longer names an orphaned migration.'),
            'store-migration-refusal-cli-offer-stale', job=job,
        )
    catalogue = store_layout.catalogue_path(root)
    store_backup._ordinary_file(catalogue, root)
    with closing(store_backup._offline_read(catalogue)) as conn:
        route = store_migrate._cutover_route(conn, name)
    state = 'not-found' if route is None else route[1]
    owner = None if route is None else route[2]
    confirmation = store_migrate.UnmarkConfirmation(job, name, store_id, state, owner)
    existing = _prior_unmark(root, confirmation)
    strings.emit('stdout', 'store-unmark-offer',
                 line=store_backup.UNMARK_OFFER_LINE.format(name=field(name)), output=stdout)
    _show_owner(store_id, state, owner, stdout)
    check('unmark', {'store_root': str(root), 'job': job, 'project': name, 'store_id': store_id,
                     'route_state': state, 'owner_job': owner},
          f'Put back the 2.9.7 folders of project {name} (job {job}) in store {root}', store_id)
    now = time.time_ns() // 1_000_000
    try:
        result = store_migrate.unmark_after_restore(root, turns, confirmation,
                                                    existing or submit.new_uuid7(now), now)
    except store_steps.StepStateUnknown as error:
        _show_migration_stop(root, turns, job, 'unmark', error, stdout, unmark_roots=offer['marked_roots'])
        return 1
    if result.lapsed:
        strings.emit('stdout', 'store-unmark-lapsed', output=stdout)
        _show_owner(result.store_id, result.route_state, result.owner_job, stdout)
        if result.detail:
            strings.emit_refusal(result.refusal, output=stdout)
        return 1
    for path in offer['marked_roots']:
        strings.emit('stdout', 'store-undo-root-back', path=field(path), output=stdout)
    return 0


def _stop_file_facts(state, aliases):
    # Admit explicit paths and digest/absence facts, never a route, lock,
    # journal record, or arbitrary exception string.
    if not isinstance(state, dict):
        return {}
    result = {}
    embedded = state.get('path')
    if isinstance(embedded, str) and Path(embedded).is_absolute():
        result[embedded] = state
    for key, value in state.items():
        if not isinstance(key, str):
            continue
        if key in aliases or Path(key).is_absolute():
            if value is None or isinstance(value, dict):
                result[aliases.get(key, key)] = value
    sides = state.get('sidefiles')
    if isinstance(sides, dict):
        for key, base in aliases.items():
            suffixes = sides.get(key)
            if isinstance(suffixes, list):
                for suffix in ('-wal', '-shm'):
                    result[base + suffix] = {} if suffix in suffixes else None
    return result


def _stop_field(facts, *, expected):
    rows = []
    for path, states in sorted(facts.items()):
        words = []
        for state in states:
            sha = None if state is None else state.get('sha256')
            if (isinstance(sha, str) and len(sha) == 64
                    and all(char in '0123456789abcdef' for char in sha)):
                words.append(strings.render('store-migration-stop-digest', digest=sha))
            elif state is None:
                words.append(strings.render('store-migration-stop-file-absent'))
            else:
                words.append(strings.render('store-migration-stop-file-unverified'))
        rows.append(strings.render('store-migration-stop-file', path=field(path),
                                   state=' or '.join(dict.fromkeys(words))))
    if rows:
        return ', '.join(rows)
    if expected:
        return strings.render('store-migration-stop-expected')
    return strings.render('store-migration-stop-unverified')


def _stop_context(root, job, error, command):
    aliases = {}
    past_release = False
    if job is None or command not in ('continue', 'undo'):
        return aliases, past_release
    try:
        with _job_read(root, job) as conn:
            journal = store_steps.Journal(conn)
            step = 'cutover-release' if command == 'continue' else 'undo-release'
            past_release = store_migrate._cancel_intent_exists(journal, step)
            if any(isinstance(state, dict) and {'src', 'dst'} <= state.keys()
                   for state in (error.before, error.after, error.observed)):
                undone = str(root / 'migrations' / job / 'undone' / 'ledger.sqlite3')
                move, _ = store_migrate._cutover_log(
                    journal, 'move', lambda target: isinstance(target, dict)
                    and (target.get('dst') == undone) == (command == 'undo'),
                )
                if move is not None:
                    aliases = {lane: target for lane in ('src', 'dst')
                               if isinstance(target := move.target.get(lane), str)
                               and Path(target).is_absolute()}
    except (OSError, ValueError, sqlite3.Error, store_layout.LayoutFault):
        # Unreadable evidence must not replace the original stop.
        pass
    return aliases, past_release


def _production_store(root):
    return approval_seal._same_root(root, store_layout.production_root().resolve())


def _show_continue(root, job, stdout, *, checked_seal_root=None, past_release=False):
    if _production_store(root):
        if past_release:
            strings.emit('stdout', 'store-cancel-cutover-release', job=job, output=stdout)
        else:
            strings.emit('stdout', 'store-migration-stop-continue', job=job, output=stdout)
        return
    if past_release:
        strings.emit('stdout', 'store-cutover-release-heading', job=job, output=stdout)

    try:
        with _job_read(root, job) as conn:
            intent, _ = store_migrate._cutover_log(store_steps.Journal(conn), 'cutover-pointer')
        seal = checked_seal_root if intent is None else intent.target['path']
    except (OSError, ValueError, sqlite3.Error, store_layout.LayoutFault,
            store_steps.StepStateUnknown, KeyError, TypeError):
        # An unreadable binding cannot justify a runnable command.
        seal = None

    shown_root = field(root)
    if (isinstance(seal, (str, Path)) and Path(seal).is_absolute() and field(seal) == str(seal)
            and shown_root == str(root)):
        command = shlex.join(('adt', 'store', 'migrate', 'continue', job,
                              '--store-root', str(root), '--seal-root', str(seal)))
        strings.emit('stdout', 'store-continue-command', command=command, output=stdout)
        return
    if shown_root == str(root):
        strings.emit('stdout', 'store-continue-supply-seal-root', job=job,
                     root=shlex.quote(shown_root), output=stdout)
    else:
        strings.emit('stdout', 'store-continue-supply-roots', job=job, output=stdout)


def _show_migration_stop(root, turns, job, command, error, stdout, *, unmark_roots=(),
                         checked_seal_root=None):
    if job is None:
        strings.emit('stdout', 'store-migration-stop-no-job', output=stdout)
    else:
        strings.emit('stdout', 'store-migration-stop', job=job, output=stdout)

    aliases, past_release = _stop_context(root, job, error, command)
    before = _stop_file_facts(error.before, aliases)
    after = _stop_file_facts(error.after, aliases)
    observed = _stop_file_facts(error.observed, aliases)
    expected = {path: [facts[path] for facts in (before, after) if path in facts]
                for path in before.keys() | after.keys()}
    strings.emit('stdout', 'store-migration-stop-match', output=stdout,
                 expected=_stop_field(expected, expected=True),
                 found=_stop_field({path: [value] for path, value in observed.items()}, expected=False))

    if command == 'unmark':
        candidates = []
        for state, facts in ((error.observed, observed), (error.before, before), (error.after, after)):
            candidates.extend(facts)
            if isinstance(state, str) and Path(state).is_absolute():
                candidates.append(state)
        roots = {Path(path) for path in unmark_roots if Path(path).is_absolute()}
        matched = {legacy for legacy in roots if any(Path(path).is_relative_to(legacy)
                                                     for path in candidates)}
        if len(matched) == 1:
            legacy, = matched
            strings.emit('stdout', 'store-migration-stop-unmark', root=field(legacy), output=stdout)
        else:
            strings.emit('stdout', 'store-migration-stop-unmark-unknown', output=stdout)
        return
    _show_migration_next(root, turns, job, command, error, stdout,
                         past_release=past_release, checked_seal_root=checked_seal_root)


def _show_migration_next(root, turns, job, command, error, stdout, *, past_release=False,
                         checked_seal_root=None):
    if job is None:
        return
    try:
        next_command = store_migrate.migration_next_command(root, turns, job, action=command,
                                                           refusal=error)
    except Exception:
        # A broken read-only selection must not obscure a stop already shown.
        next_command = 'restore'
    if next_command == 'no-job':
        return
    if command == 'cancel':
        strings.emit('stdout', 'store-migration-stop-cancel-retry-alpha', job=job, output=stdout)
        return
    match next_command:
        case 'cancel':
            strings.emit('stdout', 'store-migration-stop-cancel', job=job, output=stdout)
        case 'continue':
            _show_continue(root, job, stdout, past_release=past_release,
                           checked_seal_root=checked_seal_root)
        case 'undo' if past_release:
            strings.emit('stdout', 'store-cancel-undo-release', job=job, output=stdout)
        case 'undo':
            strings.emit('stdout', 'store-migration-stop-undo', job=job, output=stdout)
        case 'restore':
            strings.emit('stdout', 'store-migration-stop-restore-alpha', output=stdout)


def _run_migration(args, *, require, prove, stdin, stdout):
    def check(purpose, fields, description, store_id):
        principal = _terminal_check(require, prove, stdout, purpose, fields, store_id,
                                    render_act_line(description))
        _require_terminal_principal(principal)
        guard._check_lock()

    command = 'unmark' if args.store_command == 'unmark' else args.migration_command
    job = None
    if command != 'start':
        try:
            job = store_layout._canonical_job(args.job)
        except ValueError:
            if args.job:
                strings.emit('stdout', 'store-job-invalid', job=field(args.job), output=stdout)
            else:
                strings.emit('stdout', 'store-migration-job-empty', output=stdout)
            return 2
    root = _command_root(args.store_root)
    seal_root = None
    if command == 'continue':
        try:
            seal_root = approval_seal.resolve_seal_root(root, args.seal_root)
        except ValueError as error:
            reason = str(error)
            if reason == 'seal_root_not_allowed':
                strings.emit('stdout', 'store-migration-seal-root-not-allowed',
                             job=job, output=stdout)
            elif reason == 'seal_root_required':
                if args.seal_root is not None:
                    strings.emit('stdout', 'store-migration-seal-root-refused',
                                 path=field(args.seal_root) or "''", output=stdout)
                elif field(root) == str(root):
                    strings.emit('stdout', 'store-migration-seal-root-required',
                                 job=job, root=shlex.quote(str(root)), output=stdout)
                else:
                    strings.emit('stdout', 'store-migration-seal-root-required-no-command',
                                 job=job, output=stdout)
            else:
                strings.emit('stdout', 'store-command-error', command=command, root=field(root),
                             error=field(error), output=stdout)
            return 1
    try:
        if command == 'continue':
            try:
                with _job_read(root, job) as conn:
                    store_migrate.check_cutover_seal_root(store_steps.Journal(conn), job, seal_root)
            except FileNotFoundError:
                # The normal resume path handles a missing job under the lock.
                pass
        holder = 'adt store unmark' if command == 'unmark' else f'adt store migrate {command}'
        with held_store(root, holder) as guard:
            turns = store_steps.DirectTurns(root)
            try:
                if command == 'start':
                    return _start(root, args, turns, check, stdout)
                if command == 'cancel':
                    return _cancel(root, job, turns, check, stdout)
                if command == 'undo':
                    return _undo(root, job, turns, check, stdout)
                if command == 'unmark':
                    return _unmark(root, job, turns, check, stdout)
                return _resume(root, job, turns, check, stdin, stdout, seal_root=seal_root)
            except store_steps.StepStateUnknown as error:
                _show_migration_stop(root, turns, job, command, error, stdout,
                                     checked_seal_root=seal_root)
            except approvals.RecordsFault as error:
                if command != 'continue' or error.cause != 'authority.store-reverted':
                    raise
                strings.emit('stdout', 'store-migration-refusal-store-reverted', output=stdout)
                _show_migration_next(root, turns, job, command, error, stdout,
                                     checked_seal_root=seal_root)
            except approval_seal.SealUnusable as error:
                if command != 'continue':
                    raise
                strings.emit('stdout', 'store-migration-refusal-seal-unusable',
                             root=field(seal_root), output=stdout)
                _show_migration_next(root, turns, job, command, error, stdout,
                                     checked_seal_root=seal_root)
    except StoreBusy as error:
        _show_busy(error.record, stdout)
    except OperatorCheckRefused as error:
        strings.emit('stdout', 'store-operator-refusal', line=refusal_line(error), output=stdout)
    except store_backup.JobsBusy:
        strings.emit('stdout', 'store-jobs-busy', output=stdout)
    except store_backup.JobsLockError as error:
        strings.emit('stdout', 'store-job-lock-error', error=field(error.errno_name), output=stdout)
    except store_migrate.CancelRefused as error:
        _cancel_refusal(error, stdout, command_job=job, root=root)
    except store_migrate.RestoreOpen as error:
        strings.emit('stdout', 'store-restore-open', job=field(error.job_id), output=stdout)
    except store_migrate.CutoverStarted as error:
        strings.emit_refusal(strings.named_refusal(
            error, 'store-migration-refusal-cutover-started', job=job), output=stdout)
    except store_migrate.CopiedSourceError as error:
        strings.emit_refusal(strings.named_refusal(
            error, 'store-migration-refusal-copied-source', job=error.job_id), output=stdout)
    except RuntimeError as error:
        if str(error) != 'seal_already_installed':
            raise
        strings.emit('stdout', 'store-command-error', command=command, root=field(root),
                     error=field(error), output=stdout)
    except ValueError as error:
        strings.emit_refusal(error, output=stdout)
    except client.RemoteError:
        strings.emit('stdout', 'store-legacy-status-unknown', output=stdout)
    except (OSError, sqlite3.Error, store_layout.LayoutFault) as error:
        cause = error.cause if isinstance(error, store_layout.LayoutFault) else str(error)
        strings.emit('stdout', 'store-command-error', command=command, root=field(root),
                     error=field(f'{type(error).__name__}: {cause}'), output=stdout)
    return 1
