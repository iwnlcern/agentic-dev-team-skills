"""Read-only R10 checks around the Store operator commands."""

from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
import hashlib
import json
import sqlite3
import tempfile
import os
from pathlib import Path
import selectors
import shutil
import signal
import stat
import subprocess
import sys
from uuid import uuid4

from .rows import StepRecord
from .write_scope import ScopeViolation, WriteScope, connect_read_only, permit_r10_child


_NO_OFFER = 'store-unmark-no-offer'
_LOCK = 'api-service.lock'
_EMPTY_SHA256 = hashlib.sha256(b'').hexdigest()


@dataclass(frozen=True)
class Entry:
    mode: int
    device: int
    inode: int
    mtime_ns: int
    ctime_ns: int
    size: int
    sha256: str | None


def _entry(info, digest=None):
    return Entry(info.st_mode, info.st_dev, info.st_ino, info.st_mtime_ns,
                 info.st_ctime_ns, info.st_size, digest)


def _regular(path, before):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f'not a regular file: {path}')
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        after = os.fstat(stream.fileno())
    if _entry(before) != _entry(after) or _entry(after) != _entry(path.lstat()):
        raise ValueError(f'file changed during the R10 manifest read: {path}')
    return _entry(after, digest)


def _snapshot(root):
    root = Path(root)
    entries = {}

    def visit(path):
        before = path.lstat()
        name = path.relative_to(root).as_posix()
        if stat.S_ISDIR(before.st_mode):
            for child in sorted(path.iterdir()):
                visit(child)
            if _entry(before) != _entry(path.lstat()):
                raise ValueError(f'directory changed during the R10 manifest read: {path}')
            entries[name] = _entry(before)
        elif stat.S_ISREG(before.st_mode):
            entries[name] = _regular(path, before)
        else:
            raise ValueError(f'R10 manifest contains a non-regular entry: {path}')

    visit(root)
    return entries


def _same_empty_lock(before, after):
    return (before is not None and after is not None and stat.S_ISREG(before.mode)
            and before.size == 0 and before.sha256 == _EMPTY_SHA256
            and replace(after, mtime_ns=before.mtime_ns, ctime_ns=before.ctime_ns) == before)


def _changed(before, after, *, working_store=False):
    changed = []
    for name in sorted(before.keys() | after.keys() | ({_LOCK} if working_store else set())):
        old, new = before.get(name), after.get(name)
        same = _same_empty_lock(old, new) if working_store and name == _LOCK else old == new
        if not same:
            changed.append(name)
    return changed


def check_unmark(session, job, store, working_copy, retained_copy):
    """Refuse unmark without a restore offer and check both copy boundaries."""
    store_before, work_before, retained_before = map(_snapshot, (store, working_copy, retained_copy))
    act = session.act('store', 'unmark', job, '--store-root', str(store))
    observed = act.observed
    refused = (act.exit == 1 and isinstance(observed, dict) and
               observed == {'diagnostic': _NO_OFFER, 'job': job})
    changed = {'store': _changed(store_before, _snapshot(store), working_store=True),
               'working copy': _changed(work_before, _snapshot(working_copy))}
    retained_after = _snapshot(retained_copy)
    retained_changed = _changed(retained_before, retained_after)
    retained_digests = [_digest({name: entry.sha256 for name, entry in tree.items()})
                        for tree in (retained_before, retained_after)]
    return (
        StepRecord('unmark no-offer refusal', act.command, int(not refused),
                   {'exit': act.exit, 'result': observed}, {'exit': 1, 'diagnostic': _NO_OFFER, 'job': job}),
        StepRecord('unmark writes nothing', (), int(any(changed.values())), changed,
                   'no change except the working Store lock modification and change times'),
        StepRecord('unmark retained copy unchanged', (), int(bool(retained_changed)),
                   {'changed': retained_changed, 'before': retained_digests[0], 'after': retained_digests[1]},
                   'the retained copy manifest and digests do not change'),
    )


def file_manifest(root):
    """Portable file fields for a source manifest or its separate copy."""
    return {name: {'mode': stat.S_IMODE(entry.mode), 'mtime_ns': entry.mtime_ns,
                   'size': entry.size, 'sha256': entry.sha256}
            for name, entry in _snapshot(root).items() if entry.sha256 is not None}


def manifest_check(label, expected, observed):
    different = sorted(name for name in expected.keys() | observed.keys()
                       if expected.get(name) != observed.get(name))
    return StepRecord(label, (), int(bool(different)), different, 'equal file manifests')


def space_check(manifest, *, free, staged=False):
    total = sum(entry['size'] for entry in manifest.values())
    required = 5 * total
    observed = {'free_bytes': free, 'required_bytes': required}
    if staged:
        observed['verified_working_copy_bytes'] = total
    return StepRecord('real root free space', (), int(free + (total if staged else 0) < required),
                      observed, 'capacity for five times the source file bytes, including the working copy')


def accounting_checks(counts, refused, ledger_paths, manifest_paths, copied):
    declared = {key: counts[key] for key in ('imported', 'deduplicated', 'refused')}
    accounted = sum(declared.values()) == len(ledger_paths) and declared['refused'] == len(refused)
    missing = sorted(set(manifest_paths) - set(ledger_paths) - set(copied))
    extra = sorted(set(copied) - (set(manifest_paths) - set(ledger_paths)))
    return (
        StepRecord('every ledger relay accounted for', (), int(not accounted),
                   dict(declared, ledger_rows=len(ledger_paths), blocking_refusals=list(refused)),
                   'imported + deduplicated + refused equals source rows and each refusal has a blocking item'),
        StepRecord('nothing lost silently', (), int(bool(missing or extra)),
                   {'copied, not imported': sorted(copied), 'missing': missing, 'extra': extra},
                   'all manifest files without a ledger row are listed as copied, not imported'),
    )


def pin_check(expected, observed):
    return StepRecord('real root blocking item pin', (), int(expected is not None and expected != observed),
                      observed, expected if expected is not None else 'first run records all items')


REAL_ROOT_INPUT = 'R10 real-root copy and manifest on the main Mac'


def run_r10(*, fixture, real_root):
    from .rows import RowResult

    steps = list(fixture())
    held = () if real_root is not None else (REAL_ROOT_INPUT,)
    if real_root is not None and not any(step.exit for step in steps):
        steps.extend(real_root())
    outcome = 'fail' if any(step.exit for step in steps) else 'held' if held else 'pass'
    return RowResult('R10', outcome, tuple(steps), held)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _write_receipt(path, payload):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
        json.dump(payload, output, sort_keys=True, indent=2)
        output.write('\n')


def _private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
        raise ValueError(f'not an owned mode-0700 evidence directory: {path}')


def _archive(archive_root):
    if archive_root is None:
        raise ValueError('supply an explicit archive root')
    source = Path(archive_root)
    if not source.is_absolute() or source != source.resolve(strict=True):
        raise ValueError('the supplied archive must be a canonical owned directory')
    info = source.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError('the supplied archive must be a canonical owned directory')
    if (source / '.engine' / 'ledger.db-wal').exists():
        raise ValueError('the pinned 2.9.7 archive is not checkpointed')
    return source


class SpaceFloor(ValueError):
    """The archive stage failed its measured disk floor before any copy."""

    def __init__(self, step):
        self.step = step
        super().__init__(f'not enough free space before archive copy: {step.observed}')


def _copy_private_tree(source, destination):
    destination.mkdir(mode=0o700)
    _private_dir(destination)
    for child in sorted(source.iterdir()):
        target = destination / child.name
        mode = child.lstat().st_mode
        if stat.S_ISDIR(mode):
            _copy_private_tree(child, target)
        elif stat.S_ISREG(mode):
            shutil.copy2(child, target, follow_symlinks=False)
        else:
            raise ValueError(f'R10 copy contains a non-regular entry: {child}')


def _check_private_tree(root):
    for name, entry in _snapshot(root).items():
        if stat.S_ISDIR(entry.mode):
            _private_dir(root / name)


def stage_real_root(evidence, *, archive_root):
    """Prepare the external archive input on the main Mac before operator-acts."""
    if archive_root is None:
        raise ValueError('supply an explicit archive root')
    if sys.platform != 'darwin':
        raise ValueError('the real-root input is restricted to the main Mac')
    evidence = Path(evidence)
    if evidence != evidence.resolve(strict=True) or not evidence.is_relative_to(Path.home()):
        raise ValueError('the evidence directory must be canonical and under the operator home')
    _private_dir(evidence)
    source = _archive(archive_root)
    copy = evidence / 'real-root-input'
    manifest = evidence / 'real-root-source-manifest.json'
    if evidence == source or evidence.is_relative_to(source) or copy.exists() or manifest.exists():
        raise ValueError('the evidence directory must be outside the archive and the input must be new')
    before = file_manifest(source)
    space = space_check(before, free=shutil.disk_usage(evidence).free)
    if space.exit:
        raise SpaceFloor(space)
    _copy_private_tree(source, copy)
    for actual in (file_manifest(copy), file_manifest(source)):
        checked = manifest_check('archive preparation', before, actual)
        if checked.exit:
            raise ValueError(f'archive preparation manifest changed: {checked.observed}')
    _write_receipt(manifest, before)
    return copy, manifest


def _fixtures_env(area):
    return {**{name: value for name, value in os.environ.items()
               if name not in {'ADT_READY_FILE', 'ADT_KEY_FILE', 'ADT_SESSION_ID', 'PYTHONPATH', 'PYTHONHOME'}
               and not name.startswith(('ADT_PRIVATE_', 'GIT_', 'RELAY_'))}, 'TMPDIR': str(area), 'PYTHONDONTWRITEBYTECODE': '1'}


class _FailedStep(Exception):
    pass


class MigrationRun:
    """Drive product commands only. Record evidence from stopped Store files."""

    def __init__(self, session, out, head):
        self.session = session
        self.out = out
        self.head = head
        self.repo = session.repo.resolve()
        self.steps = []
        self.scope = None

    def add(self, step):
        self.steps.append(step)
        if step.exit:
            raise _FailedStep

    def note(self, label, observed, expected):
        self.add(StepRecord(label, (), 0, observed, expected))

    def _case(self, label, run, *args):
        from relay_engine import store_layout

        self.steps = []
        self.scope = scope = WriteScope(self.out / label, self.repo)
        try:
            with scope.observe():
                run(*args)
        except (_FailedStep, ScopeViolation):
            pass
        except (OSError, ValueError, sqlite3.Error, store_layout.LayoutFault, subprocess.SubprocessError) as error:
            self.steps.append(StepRecord('R10 evidence error', (), 1, str(error), 'readable stopped Store evidence'))
        finally:
            self.scope = None
            self.steps.append(StepRecord('R10 write scope', (), int(bool(scope.denied)),
                                         {'checked Python writes': scope.checked, 'denied': scope.denied},
                                         'No unexpected harness writes or out-of-scratch product targets. '
                                         'Product child writes outside argument targets are not observed. '
                                         'SQLite statements such as ATTACH and VACUUM INTO are not audited.'))
        return tuple(self.steps)

    def fixtures(self):
        return self._case('fixture', self._fixtures)

    def real_root(self, copy, manifest, pin, *, archive_root):
        if archive_root is None:
            raise ValueError('supply an explicit archive root')
        return self._case('real-root', self._real_root, copy, manifest, pin, archive_root)

    def _area(self, label):
        area = self.out / label
        area.mkdir(mode=0o700)
        return area

    def _run(self, label, argv, area, *, socket=None):
        self.scope.check_target(label, area)
        env = _fixtures_env(area)
        if socket is not None:
            self.scope.check_target(label, socket)
            env['RELAY_SOCKET'] = str(socket)
        with permit_r10_child('fixture', argv, area):
            result = subprocess.run(argv, cwd=area, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
        self.add(StepRecord(label, argv, result.returncode, result.returncode, 0))

    @contextmanager
    def _legacy(self, area, name):
        root = area / name
        root.mkdir(mode=0o700)
        command = (sys.executable, '-s', '-E', '-B', str(self.repo / 'tools/relay'))
        args = ('--root', str(root), '--timeout', '12')
        socket = root / 's'
        seat = f'{name}.orchestrator-planner'
        self._run('start synthetic 2.9.7 fixture producer', (*command, 'daemon', 'start', *args,
                  '--run-id', name, '--seat', seat, '--dispatch', name + '-boot'), area, socket=socket)
        stopped = False

        def file_notice_and_stop():
            nonlocal stopped
            key, = sorted((root / '.engine' / 'seats' / seat).glob('*.key'))
            drafts = root / '.engine' / 'drafts'
            draft = drafts / 'final-notice.md'
            with self.scope.preserve(drafts, draft):
                drafts.mkdir(mode=0o700, exist_ok=True)
                output = draft.open('x')
            with output:
                output.write(f"""# Final 2.9.7 notice for the synthetic R10 fixture

ROLE: Orchestrator Planner
PHASE: SITREP
AUTHORITY: report-only
DISPATCH_ID: {name}-final-notice
PARENT_DISPATCH_ID: {name}-boot
RUN_ID: {name}
CEREMONY_TIER: tiny
EVIDENCE_TARGET: E1
HUMAN_GATE_REQUIRED: no
FROM: {seat}
TO: operator
SUBJECT: Stop this synthetic 2.9.7 root for migration.

Stop work on this synthetic root.
Use the v3 Store after the move.

FINAL_GIT_STATUS_SHORT: None. This is a synthetic root.
""")
            self._run('file synthetic final 2.9.7 notice',
                      (*command, 'submit', str(draft), *args, '--key', str(key)), area, socket=socket)
            self._run('stop synthetic 2.9.7 fixture producer', (*command, 'daemon', 'stop', *args),
                      area, socket=socket)
            stopped = True
            source = file_manifest(root)
            self.note('synthetic fixture producer receipt', _digest(source), 'source manifest SHA-256')
            return source

        try:
            yield root, file_notice_and_stop
        finally:
            if not stopped:
                self._run('stop synthetic fixture producer after refusal',
                          (*command, 'daemon', 'stop', *args), area, socket=socket)

    def _service_cycle(self, area, store, anchor, *, seal_root, initialize=False):
        self.scope.check_target('isolated Store workspace', area)
        self.scope.check_target('isolated Store root', store)
        self.scope.check_target('isolated seal root', seal_root)
        argv = (sys.executable, '-s', '-E', '-B', str(self.repo / 'tools/isolated-start.py'),
                '--candidate', str(self.repo), '--interpreter', sys.executable,
                '--workspace', str(area), '--root', str(store), '--seal-root', str(seal_root),
                '--project', anchor, '--head', self.head)
        if initialize:
            argv += ('--initialize', '--project-name', 'R10 anchor')
        transcript = area / ('service-initialize.log' if initialize else 'service-restart.log')
        ready = False
        with os.fdopen(os.open(transcript, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as log:
            with permit_r10_child('service', argv, area):
                child = subprocess.Popen(argv, cwd=area, env=_fixtures_env(area), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=log, start_new_session=True)
            with child as parent:
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(parent.stdout, selectors.EVENT_READ)
                        if selector.select(35):
                            line = parent.stdout.readline().rstrip(b'\n')
                            ready = bool(line and Path(os.fsdecode(line)).is_relative_to(area))
                finally:
                    if parent.poll() is None:
                        parent.send_signal(signal.SIGTERM)
                    try:
                        stopped, _ = parent.communicate(timeout=25)
                    except subprocess.TimeoutExpired:
                        parent.kill()
                        stopped, _ = parent.communicate(timeout=5)
        retired = b'The Store stopped cleanly and its verified restart receipt was retained.' in stopped.splitlines()
        seen = {'ready under scratch': ready, 'retirement receipt': retired, 'exit': parent.returncode}
        self.add(StepRecord('initialize isolated Store' if initialize else 'restart and stop isolated Store',
                            argv, int(not (ready and retired and parent.returncode == 0)), seen,
                            'G12 validates ready and retirement; next Store act runs stopped'))

    def _act(self, store, *args):
        step = self._checked_act(store, *args)
        self.add(step)

    def _checked_act(self, store, *args):
        self.scope.check_target('adt store', store)
        return self.session.act(*args, '--store-root', str(store))

    def _move(self, store, work, name, *, seal_root, notice=None, on_refusal=None):
        from relay_engine import store_cli, store_migrate

        self.scope.check_target('migration input', work)
        self._act(store, 'store', 'migrate', 'start', name, str(work))
        source = notice() if notice is not None else None
        job, = store_cli.find_started(store, store_migrate.MigrationManifest('new-project', name, (work,)))
        act = self._checked_act(store, 'store', 'migrate', 'continue', job,
                               '--seal-root', str(seal_root))
        self.steps.append(act)
        phase, data, _ = store_cli._job_state(store, job)
        if act.exit:
            if on_refusal is not None and phase in ('copy', 'import', 'check'):
                on_refusal(job, data)
            raise _FailedStep
        self.add(StepRecord('migration finished', (), int(phase != 'cutover'),
                            {'job': job, 'phase': phase}, 'cutover completed'))
        return job, data, source

    def _read_stopped_ledger(self, path):
        from relay_engine import store_layout

        # Preserve Store's stopped-writer rule. The scope admits only explicit URI reads.
        wal = Path(str(path) + '-wal').exists()
        if wal and not Path(str(path) + '-shm').exists():
            raise store_layout.LayoutFault('no-writer')
        return connect_read_only(path, immutable=not wal)

    def _retain(self, area, store, work, job, data, source_manifest, *, private_copy=False):
        from relay_engine import store_layout

        retained = area / 'retained'
        retained.mkdir(mode=0o700)
        project = data['project_id']
        with closing(self._read_stopped_ledger(store_layout.ledger_path(store, project))) as ledger:
            with closing(ledger.execute('SELECT * FROM imported_relays ORDER BY rowid')) as cursor:
                imports = cursor.fetchall()
        _snapshot(store)
        _snapshot(work)
        for source, destination in ((store, retained / 'store'), (work, retained / 'legacy')):
            permit = nullcontext() if self.scope is None else self.scope.preserve(destination, subtree=True)
            with permit:
                if private_copy:
                    _copy_private_tree(source, destination)
                else:
                    shutil.copytree(source, destination, copy_function=shutil.copy2)
        files = file_manifest(retained)
        receipt = {'head': self.head, 'project': project, 'job': job, 'state': 'cutover',
                   'source_manifest_sha256': _digest(source_manifest), 'imported_relays': len(imports),
                   'imported_relays_sha256': _digest(imports), 'files': files}
        _write_receipt(retained / 'receipt.json', receipt)
        self.note('retain migrated copy before other acts',
                  {'receipt': str(retained / 'receipt.json'), 'sha256': _digest(receipt)},
                  'retained Store, migrated working root and receipt')
        return retained

    def _unmark(self, store, work, retained, job):
        self.scope.check_target('adt store unmark', store)
        steps = check_unmark(self.session, job, store, work, retained)
        self.steps.extend(steps)
        if any(step.exit for step in steps):
            raise _FailedStep

    def _fixtures(self):
        area = self._area('fixture')
        store = area / 'store'
        seal_root = area / 'approval-seal'
        anchor = str(uuid4())
        self._service_cycle(area, store, anchor, seal_root=seal_root, initialize=True)
        with self._legacy(area, 'r10fixture') as (work, notice):
            job, data, source = self._move(store, work, 'r10-fixture', seal_root=seal_root, notice=notice)
        self._service_cycle(area, store, anchor, seal_root=seal_root)
        retained = self._retain(area, store, work, job, data, source)
        self._unmark(store, work, retained, job)
        with self._legacy(area, 'r10undo') as (undo_root, notice):
            undo, _, original = self._move(store, undo_root, 'r10-undo', seal_root=seal_root, notice=notice)
        self._act(store, 'store', 'migrate', 'undo', undo)
        self.add(manifest_check('undo returns the second legacy root unchanged', original, file_manifest(undo_root)))

    def _external_path(self, path, *, directory=False):
        if not path.is_absolute() or path != path.resolve(strict=True):
            raise ValueError('real-root evidence paths must be absolute and canonical')
        if (not path.is_relative_to(self.out.parent) or path == self.out.parent
                or path.is_relative_to(self.out) or self.out.is_relative_to(path)):
            raise ValueError('real-root inputs must be in the same evidence directory as --out')
        parent = path if directory else path.parent
        for folder in (parent, *parent.parents):
            _private_dir(folder)
            if folder == self.out.parent:
                break
        if not directory and (not path.is_file() or path.stat().st_uid != os.geteuid()):
            raise ValueError('the real-root manifest and pin must be ordinary owned files')
        return path

    @contextmanager
    def _store_read_scratch(self, area):
        # Store's read-only copied-ledger observer duplicates SQLite files for
        # verification. Keep its temporary duplicate in the run evidence tree.
        previous = tempfile.tempdir
        temporary = tempfile.TemporaryDirectory(prefix='r10-read-', dir=area)
        with self.scope.preserve(Path(temporary.name), subtree=True), temporary as folder:
            tempfile.tempdir = folder
            try:
                yield
            finally:
                tempfile.tempdir = previous

    def _real_report(self, area, store, job, data, source_manifest, ledger_paths, pin):
        from relay_engine import store_import, store_migrate

        job_dir = store / 'migrations' / job
        with self._store_read_scratch(area):
            sources = store_migrate._read_committed_sources(job_dir, 'check', data, job, prepared_ok=True)
        source, = sources
        copied = {name: {'size': values[0], 'sha256': values[1]}
                  for name, values in source.manifest.items()}
        records = {name: {key: row[key] for key in ('size', 'sha256')} for name, row in source_manifest.items()}
        self.add(manifest_check('Store copy receipt faithful', records, copied))
        relay_plan = store_import.plan_relays(sources)
        initial = store_import.Report(relay_plan, store_import.plan_identities(sources, {}))
        selected = data.get('decisions', {})
        checked = store_import.Report(relay_plan, store_import.plan_identities(sources, selected),
                                      store_id=data['store_id'], project_id=data['project_id'])
        captured = {'manifest_sha256': _digest(source_manifest), 'items': initial.unresolved(),
                    'answers': selected, 'remaining': checked.unresolved()}
        _write_receipt(area / 'real-root-answer-pin.json', captured)
        check = pin_check(pin, captured)
        self.add(check)
        self.add(StepRecord('real root blocking items resolved', (), int(bool(captured['remaining'])),
                            captured['remaining'], 'no unresolved blocking items'))
        refused = [item.reason + ': ' + item.item for item in relay_plan.listed if item.blocking
                   and item.reason != 'repeated hour needs matching file mtime']
        for step in accounting_checks(checked.counts, refused, ledger_paths, source_manifest,
                                      sorted(set(copied) - set(ledger_paths))):
            self.add(step)

    def _real_root(self, copy, manifest, pin, archive_root):
        source = _archive(archive_root)
        area = self._area('real-root')
        _private_dir(self.out.parent)
        copy = self._external_path(copy, directory=True)
        _check_private_tree(copy)
        manifest = self._external_path(manifest)
        expected = json.loads(manifest.read_text())
        pin = json.loads(self._external_path(pin).read_text()) if pin is not None else None
        if copy == source or copy.is_relative_to(source):
            raise ValueError('only a separate real-root copy may migrate')
        reference = file_manifest(source)
        try:
            self.add(manifest_check('supplied real-root manifest matches source', reference, expected))
            if pin is not None:
                pinned_digest = pin.get('manifest_sha256') if isinstance(pin, dict) else None
                digest = _digest(reference)
                self.add(StepRecord('real root pinned source digest', (), int(pinned_digest != digest),
                                    digest, pinned_digest))
                answers = pin.get('answers')
                if not isinstance(answers, dict) or not all(answer in ('finished', 'running')
                                                            for answer in answers.values()):
                    raise ValueError('the real-root answer pin has invalid team answers')
                print('Real-root pinned team answers (type them at the Store prompts):', flush=True)
                print(json.dumps(answers, sort_keys=True), flush=True)
            self.add(manifest_check('copy faithful', reference, file_manifest(copy)))
            self.add(space_check(reference, free=shutil.disk_usage(area).free, staged=True))
            work = area / 'legacy'
            with self.scope.relocate(copy):
                copy.rename(work)
            self.add(manifest_check('working copy faithful before migration', reference, file_manifest(work)))
            with closing(self._read_stopped_ledger(work / '.engine' / 'ledger.db')) as ledger:
                with closing(ledger.execute('SELECT rendered_path FROM relays ORDER BY seq')) as cursor:
                    paths = [row[0] for row in cursor]
            store = area / 'store'
            seal_root = area / 'approval-seal'
            anchor = str(uuid4())
            self._service_cycle(area, store, anchor, seal_root=seal_root, initialize=True)
            def refused(job, data):
                self._real_report(area, store, job, data, reference, paths, pin)

            job, data, _ = self._move(store, work, 'r10-real-root', seal_root=seal_root, on_refusal=refused)
            self._service_cycle(area, store, anchor, seal_root=seal_root)
            retained = self._retain(area, store, work, job, data, reference, private_copy=True)
            self._real_report(area, store, job, data, reference, paths, pin)
            self._unmark(store, work, retained, job)
        finally:
            self.steps.append(manifest_check('source unchanged', reference, file_manifest(source)))
