"""Exercise signed cold startup with a test signer and native process peers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import ctypes
from dataclasses import replace
import importlib
import io
import json
import inspect
import os
from pathlib import Path
import runpy
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from relay_engine import operator_terminal
from relay_engine.tests.test_api_service import runtime_home


STORE = str(UUID(int=1))
PROJECT = str(UUID(int=2))
WINDOW = 120_000_000_000
ISSUED = 2**53 - 1
EXPIRES = ISSUED + WINDOW


def installed_key(path, _stat):
    return operator_terminal._installed_key(
        str(path), lambda item: type('Metadata', (), {
            'st_uid': 0, 'st_mode': 0o100644 if item == str(path) else 0o40755})()
    )


def synthetic_birth(selection, consume, *, incomplete=False):
    """Use the checked production-kind reservation with a synthetic selection."""
    from relay_engine import approval_seal, store_layout
    guard, enrollment = store_layout.IncumbentGuard._create_new(
        selection.root, selection.store, selection.project, kind='production',
        consume_production_birth=consume)
    with guard:
        idle, _ = guard.enroll_new(enrollment)
        from relay_engine import owner_start
        process = owner_start.NativeIdentity.current()
        owner = store_layout._IncumbentOwner(str(uuid4()), *process, str(selection.root.parent), 'off')
        armed = guard.arm(idle, owner)
        if incomplete:
            raise store_layout.LayoutFault('synthetic-birth-unsettled')
        with tempfile.TemporaryDirectory(prefix='birth-seal-', dir=selection.root.parent) as scratch:
            with approval_seal.install_for_root(Path(scratch).resolve(), clock_ms=lambda: 1,
                                                report=lambda _: None):
                guard._materialize_birth(armed, project_name=selection.project_name, now_ms=1)
        proof = guard._retirement_proof(armed, b'synthetic birth settled')
        idle = guard.retire(armed, proof)
        return store_layout._encode_idle_receipt(idle, proof)


def child_main(path, pub, root, clock, wrong_parent):
    from relay_engine import owner_start as startup

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.connect(path)
            with (patch('relay_engine.store_layout.production_root', return_value=Path(root)),
                  patch.object(operator_terminal, '_installed_key', return_value=installed_key(pub, None)),
                  patch.object(startup, '_clock_ns', return_value=int(clock))):
                selection = startup.StartSelection.checked(
                    root, STORE, PROJECT, project_name='Example', initialize=True, bridge_port=0)
                if wrong_parent == '1':
                    with patch.object(startup.os, 'getppid', return_value=1):
                        startup.verify_child_start(channel, selection, deadline=time.monotonic() + 5)
                verified = startup.verify_child_start(channel, selection, deadline=time.monotonic() + 5)
            return 'accepted' if verified.selection == selection else 'wrong selection'
    except startup.StartupRefused as error:
        return error.reason


class StartableProjectsTests(unittest.TestCase):
    OTHER = str(UUID(int=3))

    def setUp(self):
        from relay_engine import owner_start, store_layout

        self.startup = owner_start
        self.layout = store_layout
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / '.adt'
        self.enterContext(patch.object(self.layout, 'production_root', return_value=self.root))
        self.frame = self.birth(self.root)
        self.directory = self.home / '.adt-owner' / 'receipts'
        self.directory.parent.mkdir(mode=0o700)
        self.directory.mkdir(mode=0o700)
        self.keep(PROJECT, self.frame)

    def birth(self, root):
        with patch.object(self.layout, 'production_root', return_value=root):
            selection = self.startup.StartSelection.checked(
                root, STORE, PROJECT, initialize=True, project_name='Example')
            return synthetic_birth(selection, lambda *_: None)

    def keep(self, project, frame, suffix=''):
        name = self.startup._receipt_name(self.root, project) + suffix
        fd = os.open(self.directory / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'wb') as output:
            output.write(frame)

    def snapshot(self):
        records = {}
        for path in self.directory.iterdir():
            info = path.stat()
            records[path.name] = (info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, path.read_bytes())
        record = self.root / self.layout._INCUMBENT
        return records, record.read_bytes(), sorted(path.name for path in self.root.iterdir())

    def test_startable_projects_verifies_and_lists_in_input_order_under_one_guard(self):
        idle, proof = self.layout._decode_idle_receipt(self.frame)
        other_proof = replace(proof, project=self.OTHER)
        other_idle = replace(idle, project=self.OTHER, disposition=other_proof.summary())
        self.keep(self.OTHER, self.layout._encode_idle_receipt(other_idle, other_proof))
        guard = self.layout.IncumbentGuard
        with patch.object(guard, 'acquire', wraps=guard.acquire) as acquire:
            # Only the currently published frame verifies on a real store.
            self.assertEqual(self.startup.startable_projects(self.root, (self.OTHER, PROJECT)), (PROJECT,))
            self.assertEqual(acquire.call_count, 1)
        # Simulate a verifier admitting both receipts to check the API's input order.
        with patch.object(guard, 'verify_idle', autospec=True) as verify:
            self.assertEqual(self.startup.startable_projects(self.root, (self.OTHER, PROJECT)),
                             (self.OTHER, PROJECT))
        self.assertEqual([call.args[1].project for call in verify.call_args_list], [self.OTHER, PROJECT])
        with guard.acquire(self.root):
            pass

    def test_startable_projects_excludes_each_receipt_refusal(self):
        self.assertEqual(self.startup.startable_projects(self.root, (self.OTHER,)), ())
        self.keep(PROJECT, self.frame, '.pending')
        self.assertEqual(self.startup.startable_projects(self.root, (PROJECT,)), ())
        (self.directory / (self.startup._receipt_name(self.root, PROJECT) + '.pending')).unlink()
        self.keep(self.OTHER, self.frame)
        self.assertEqual(self.startup.startable_projects(self.root, (self.OTHER,)), ())
        other_root = self.home / 'other'
        self.keep(PROJECT, self.birth(other_root))
        self.assertEqual(self.startup.startable_projects(self.root, (PROJECT,)), ())
        self.assertEqual(self.startup.startable_projects(other_root, (PROJECT,)), ())
        idle, proof = self.layout._decode_idle_receipt(self.frame)
        stale = replace(proof, evidence=b'different valid disposition')
        self.keep(PROJECT, self.layout._encode_idle_receipt(replace(idle, disposition=stale.summary()), stale))
        self.assertEqual(self.startup.startable_projects(self.root, (PROJECT,)), ())

    def test_startable_projects_does_not_change_receipts_or_store_record(self):
        before = self.snapshot()
        self.assertEqual(self.startup.startable_projects(self.root, (self.OTHER, PROJECT)), (PROJECT,))
        self.assertEqual(self.snapshot(), before)

    def test_startable_projects_held_guard_returns_none_without_releasing_holder(self):
        child = '''
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print('held', flush=True)
sys.stdin.read()
'''
        lock = self.root / self.layout._INCUMBENT_LOCK
        with subprocess.Popen([sys.executable, '-B', '-c', child, str(lock)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as holder:
            try:
                self.assertTrue(select.select([holder.stdout], [], [], 10)[0], 'holder not ready')
                self.assertEqual(holder.stdout.readline(), 'held\n')
                self.assertIsNone(self.startup.startable_projects(self.root, (PROJECT,)))
                with self.assertRaisesRegex(self.layout.LayoutFault, '^store-locked$'):
                    self.layout.IncumbentGuard.acquire(self.root)
            finally:
                holder.stdin.close()
                holder.wait(timeout=10)
        self.assertEqual(holder.returncode, 0)


class OwnerStartupBoundaryTests(unittest.TestCase):
    BOOT = str(UUID(int=7))

    def _isolated_seal_fixture(self):
        from relay_engine import approval_seal, owner_start, store_layout

        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        workspace = base / 'workspace'
        workspace.mkdir(mode=0o700)
        production = base / 'production-seal'
        production.mkdir(mode=0o700)
        self.enterContext(patch.object(approval_seal, 'production_root', return_value=production))
        self.enterContext(patch.object(store_layout, 'production_root', return_value=base / 'production'))
        selection = SimpleNamespace(root=workspace / 'store', seal_root=workspace / 'seal',
                                    project=PROJECT, initialize=True, project_name='Example')
        return owner_start, approval_seal, store_layout, selection, production

    def test_isolated_birth_installs_given_seal(self):
        startup, seal, layout, selection, _ = self._isolated_seal_fixture()
        materialize = layout.IncumbentGuard._materialize_birth
        observed = []

        def observe(guard, *args, **kwargs):
            observed.append(seal._service)
            return materialize(guard, *args, **kwargs)

        with patch.object(layout.IncumbentGuard, '_materialize_birth', observe):
            startup._isolated_birth(selection, STORE)
        [installed] = observed
        self.assertIsInstance(installed, seal.SealService)
        self.assertEqual(installed.folder.root, selection.seal_root)
        with self.assertRaisesRegex(RuntimeError, '^seal_not_installed$'):
            seal._installed()

    def test_isolated_seal_root_refusals(self):
        startup, _, _, selection, production = self._isolated_seal_fixture()
        workspace = selection.root.parent
        for value in (None, Path('relative'), str(workspace / 'seal') + '/', workspace / '..' / 'seal',
                      workspace / '..', workspace.parent / 'outside', selection.root, production, production / 'inside',
                      production.parent):
            with self.subTest(value=value):
                with self.assertRaisesRegex(startup.StartupRefused, '^startup_selection$'):
                    startup.isolated_selection(selection.root, PROJECT, seal_root=value,
                                               initialize=True, project_name='Example')
                self.assertEqual(list(workspace.iterdir()), [])
                self.assertEqual(list(production.iterdir()), [])

        selection.seal_root.symlink_to(production, target_is_directory=True)
        with self.assertRaisesRegex(startup.StartupRefused, '^startup_selection$'):
            startup.isolated_selection(selection.root, PROJECT, seal_root=selection.seal_root,
                                       initialize=True, project_name='Example')
        selection.seal_root.unlink()

        selection.seal_root.mkdir(mode=0o700)
        lstat = Path.lstat

        def same_identity(path):
            return lstat(selection.seal_root if path == production else path)

        with (patch.object(Path, 'lstat', same_identity),
              self.assertRaisesRegex(startup.StartupRefused, '^startup_selection$')):
            startup.isolated_selection(selection.root, PROJECT, seal_root=selection.seal_root,
                                       initialize=True, project_name='Example')
        self.assertFalse(selection.root.exists())
        self.assertEqual(list(selection.seal_root.iterdir()), [])
        self.assertEqual(list(production.iterdir()), [])

    def test_missing_case_variant_seal_root_refused_before_birth_and_serve(self):
        startup, seal, _, selection, production = self._isolated_seal_fixture()
        workspace = selection.root.parent
        production = workspace / production.name
        with patch.object(seal, 'production_root', return_value=production):
            for root_name in (selection.root, production):
                candidate = root_name.with_name(root_name.name.upper())
                with self.subTest(root_name=root_name.name, entry='birth'):
                    with self.assertRaisesRegex(startup.StartupRefused, '^startup_selection$'):
                        startup.isolated_selection(selection.root, PROJECT, seal_root=candidate,
                                                   initialize=True, project_name='Example')
                with self.subTest(root_name=root_name.name, entry='serve'):
                    with self.assertRaisesRegex(ValueError, '^seal_root_required$'):
                        seal.resolve_seal_root(selection.root, candidate)
                self.assertEqual(list(workspace.iterdir()), [])
            self.assertEqual(seal.resolve_seal_root(selection.root, selection.seal_root),
                             selection.seal_root)
            self.assertEqual(
                startup.isolated_selection(selection.root, PROJECT, seal_root=selection.seal_root,
                                           initialize=True, project_name='Example').seal_root,
                selection.seal_root,
            )

    def test_serving_refuses_seal_root_nested_with_production(self):
        _, seal, _, selection, default_production = self._isolated_seal_fixture()
        production = default_production.parent / 'production-area' / 'seal'
        production.mkdir(parents=True)
        self.enterContext(patch.object(seal, 'production_root', return_value=production))
        base_entries = set(production.parent.iterdir())
        for candidate in (production.parent, production / 'isolated'):
            with self.subTest(candidate=candidate):
                with self.assertRaisesRegex(ValueError, '^seal_root_required$'):
                    seal.resolve_seal_root(selection.root, candidate)
        self.assertEqual(seal.resolve_seal_root(selection.root, selection.seal_root),
                         selection.seal_root)
        self.assertEqual(set(production.parent.iterdir()), base_entries)
        self.assertEqual(list(production.iterdir()), [])
        self.assertEqual(list(selection.root.parent.iterdir()), [])

    def test_serving_refuses_missing_normalization_variant_of_store_name(self):
        _, seal, _, selection, _ = self._isolated_seal_fixture()
        store = selection.root.with_name('caf\u00e9')
        candidate = store.with_name('cafe\u0301')
        self.assertNotEqual(store.name, candidate.name)
        with self.assertRaisesRegex(ValueError, '^seal_root_required$'):
            seal.resolve_seal_root(store, candidate)
        self.assertEqual(list(store.parent.iterdir()), [])

    def test_isolated_seal_root_refuses_production_sibling(self):
        startup, seal, _, selection, production = self._isolated_seal_fixture()
        workspace = selection.root.parent
        production = workspace / production.name
        with patch.object(seal, 'production_root', return_value=production):
            self.assertEqual(
                startup.isolated_selection(selection.root, PROJECT, seal_root=selection.seal_root,
                                           initialize=True, project_name='Example').seal_root,
                selection.seal_root,
            )
            with self.assertRaisesRegex(startup.StartupRefused, '^startup_selection$'):
                startup.isolated_selection(selection.root, PROJECT, seal_root=production,
                                           initialize=True, project_name='Example')
        self.assertEqual(list(workspace.iterdir()), [])

    def test_isolated_path_never_opens_production_seal(self):
        import builtins
        startup, seal, layout, selection, production = self._isolated_seal_fixture()
        canary = production / 'canary'
        canary.write_text('untouched')
        events = []

        def guard(operation):
            def check(path, *args, **kwargs):
                if not isinstance(path, int):
                    name = Path(os.fsdecode(path))
                    if name.is_relative_to(production):
                        self.fail(f'production seal accessed: {name}')
                    if name.is_relative_to(selection.root.parent):
                        events.append(name)
                return operation(path, *args, **kwargs)
            return check

        materialize = layout.IncumbentGuard._materialize_birth

        def observe(writer, *args, **kwargs):
            seal._installed()
            return materialize(writer, *args, **kwargs)

        with (patch.object(builtins, 'open', guard(builtins.open)),
              patch.object(io, 'open', guard(io.open)),
              patch.object(os, 'open', guard(os.open)),
              patch.object(os, 'mkdir', guard(os.mkdir)),
              patch.object(os, 'listdir', guard(os.listdir)),
              patch.object(os, 'scandir', guard(os.scandir)),
              patch.object(layout.IncumbentGuard, '_materialize_birth', observe)):
            with self.assertRaisesRegex(AssertionError, 'production seal accessed'):
                canary.read_text()
            checked = startup.isolated_selection(selection.root, PROJECT, seal_root=selection.seal_root,
                                                initialize=True, project_name='Example')
            startup._isolated_birth(checked, STORE)
        self.assertTrue(events)
        self.assertEqual(canary.read_text(), 'untouched')

    def test_isolated_birth_seal_mapping(self):
        startup, seal, layout, selection, _ = self._isolated_seal_fixture()
        for index, failure in enumerate((seal.SealUnusable('fixture', None),
                                         RuntimeError('seal_already_installed'), RuntimeError('other'))):
            with self.subTest(failure=failure):
                selection.root = selection.root.parent / f'store-{index}'
                if failure.args == ('seal_already_installed',):
                    outer = seal.install_for_root(selection.seal_root, clock_ms=lambda: 0,
                                                  report=lambda *_: None)
                    inject = patch.object(layout.IncumbentGuard, '_materialize_birth',
                                          side_effect=AssertionError('already-installed seal reached materialize'))
                else:
                    outer = nullcontext()
                    inject = patch.object(layout.IncumbentGuard, '_materialize_birth', side_effect=failure)
                if failure.args == ('other',):
                    with outer, inject, self.assertRaisesRegex(RuntimeError, '^other$') as caught:
                        startup._isolated_birth(selection, STORE)
                    self.assertIs(caught.exception, failure)
                else:
                    with outer, inject, self.assertRaisesRegex(startup.StartupRefused, '^birth-seal-unusable$'):
                        startup._isolated_birth(selection, STORE)
                if failure.args == ('seal_already_installed',):
                    self.assertFalse(selection.root.exists())

    def test_isolated_start_script_requires_seal_root(self):
        tool = Path(__file__).resolve().parents[3] / 'tools' / 'isolated-start.py'
        with (patch('relay_engine.owner_start.isolated_selection') as select_root,
              redirect_stderr(io.StringIO()) as diagnostic):
            runner = runpy.run_path(str(tool))
            with self.assertRaises(SystemExit) as caught:
                runner['main'](['--candidate', str(tool.parents[1]), '--interpreter', sys.executable,
                                '--workspace', '/unused', '--root', '/unused/store',
                                '--head', 'a' * 40, '--project', PROJECT])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn('--seal-root', diagnostic.getvalue())
        select_root.assert_not_called()

    def test_isolated_selection_refusals(self):
        from relay_engine import owner_start, store_layout

        with tempfile.TemporaryDirectory() as scratch:
            base = Path(scratch).resolve()
            production = base / 'production'
            production.mkdir(mode=0o700)
            workspace = base / 'workspace'
            workspace.mkdir(mode=0o700)
            foreign = base / 'foreign'
            foreign.write_bytes(b'untouched')
            before = foreign.stat()
            open_workspace = base / 'shared'
            open_workspace.mkdir()
            open_workspace.chmod(0o755)
            alias = workspace / 'alias'
            alias.symlink_to(production, target_is_directory=True)
            linked_parent = base / 'linked'
            linked_parent.symlink_to(workspace, target_is_directory=True)
            present = workspace / 'present'
            present.mkdir(mode=0o700)
            leaf = workspace / 'new'
            cases = (
                ('production', production, PROJECT, False, None),
                ('resolved production', alias, PROJECT, False, None),
                ('descendant of production', production / 'new', PROJECT, True, 'Example'),
                ('ancestor of production', base, PROJECT, False, None),
                ('nonprivate workspace', open_workspace / 'new', PROJECT, True, 'Example'),
                ('relative root', Path('relative'), PROJECT, True, 'Example'),
                ('dot-dot root', workspace / '..' / 'new', PROJECT, True, 'Example'),
                ('linked parent', linked_parent / 'new', PROJECT, True, 'Example'),
                ('noncanonical project', leaf, 'NOT-CANONICAL', True, 'Example'),
                ('existing leaf', present, PROJECT, True, 'Example'),
                ('missing project name', leaf, PROJECT, True, None),
                ('unexpected project name', present, PROJECT, False, 'Example'),
            )
            with patch.object(store_layout, 'production_root', return_value=production):
                for label, root, project, initialize, name in cases:
                    with self.subTest(label=label):
                        with self.assertRaisesRegex(owner_start.StartupRefused, '^startup_selection$'):
                            owner_start.isolated_selection(root, project, seal_root=root.parent / 'seal', initialize=initialize, project_name=name)
                        self.assertEqual(foreign.read_bytes(), b'untouched')
                        self.assertTrue(os.path.samestat(before, foreign.stat()))
                        self.assertFalse(leaf.exists())
                with patch.object(owner_start.os, 'geteuid', return_value=workspace.stat().st_uid + 1):
                    with self.assertRaisesRegex(owner_start.StartupRefused, '^startup_selection$'):
                        owner_start.isolated_selection(leaf, PROJECT, seal_root=leaf.parent / 'seal', initialize=True, project_name='Example')
                stat_path = Path.stat
                with patch.object(Path, 'stat', autospec=True,
                                  side_effect=lambda path, **kwargs: stat_path(
                                      present if path == production else path, **kwargs)):
                    with self.assertRaisesRegex(owner_start.StartupRefused, '^startup_selection$'):
                        owner_start.isolated_selection(present, PROJECT, seal_root=present.parent / 'seal', initialize=False, project_name=None)
                good = owner_start.isolated_selection(leaf, PROJECT, seal_root=leaf.parent / 'seal', initialize=True, project_name='Example')
                self.assertEqual((good.root, good.project, good.initialize, good.project_name),
                                 (leaf, PROJECT, True, 'Example'))

    def test_isolated_selection_excludes_production_receipt_parent(self):
        from relay_engine import owner_start

        with tempfile.TemporaryDirectory() as scratch:
            base = Path(scratch).resolve()
            home = base / 'home'
            home.mkdir(mode=0o700)
            workspace = base / 'workspace'
            workspace.mkdir(mode=0o700)
            link = base / 'link'
            link.symlink_to(home, target_is_directory=True)
            prod = home / '.adt'
            with patch.object(owner_start, '_production_root', return_value=prod):
                for parent in (home, link):
                    with self.subTest(parent=parent):
                        with self.assertRaisesRegex(owner_start.StartupRefused, '^startup_selection$'):
                            owner_start.isolated_selection(
                                parent / 'new', PROJECT, seal_root=parent / 'seal', initialize=True, project_name='Example')
                good = owner_start.isolated_selection(
                    workspace / 'new', PROJECT, seal_root=workspace / 'seal', initialize=True, project_name='Example')
                self.assertEqual(good.root, workspace / 'new')

                # Make the production parent report the same inode as the
                # separately spelled open directory, as with a mount alias.
                real_stat = Path.stat
                with patch.object(Path, 'stat', autospec=True,
                                  side_effect=lambda path, **kw: real_stat(
                                      workspace if path == home else path, **kw)):
                    with self.assertRaisesRegex(owner_start.StartupRefused, '^startup_selection$'):
                        owner_start.isolated_selection(
                            workspace / 'new', PROJECT, seal_root=workspace / 'seal', initialize=True, project_name='Example')
            self.assertFalse(list(home.iterdir()))
            self.assertFalse(list(workspace.iterdir()))

    def test_darwin_boot_read_checks_length_and_call_failures(self):
        from relay_engine import lifecycle_paths, owner_start

        self.assertTrue(hasattr(lifecycle_paths, '_darwin_boot_session'))
        read_boot = lifecycle_paths._darwin_boot_session
        frame = self.BOOT.encode('ascii') + b'\0'
        cases = (
            ('ok', len(frame), len(frame), frame, None),
            ('size-error', len(frame), len(frame), frame, OSError),
            ('fill-error', len(frame), len(frame), frame, OSError),
            ('zero-size', 0, 0, b'', ValueError),
            ('large-size', 65, 0, b'', ValueError),
            ('zero-length', len(frame), 0, frame, ValueError),
            ('large-length', len(frame), len(frame) + 1, frame, ValueError),
            ('missing-nul', len(frame), len(frame), frame[:-1] + b'x', ValueError),
        )
        for cut, size, length, data, error_type in cases:
            with self.subTest(cut=cut):
                calls = []

                def sysctlbyname(name, buffer, size_pointer, new_value, new_size):
                    self.assertEqual(name, b'kern.bootsessionuuid')
                    self.assertIsNone(new_value)
                    self.assertEqual(new_size, 0)
                    length_pointer = ctypes.cast(size_pointer, ctypes.POINTER(ctypes.c_size_t))
                    calls.append(buffer is not None)
                    if buffer is None:
                        length_pointer[0] = size
                        return -1 if cut == 'size-error' else 0
                    self.assertEqual(length_pointer[0], size)
                    ctypes.memmove(buffer, data, len(data))
                    length_pointer[0] = length
                    return -1 if cut == 'fill-error' else 0

                if error_type is None:
                    self.assertEqual(read_boot(sysctlbyname), self.BOOT)
                    self.assertEqual(calls, [False, True])
                    continue

                def native_identity(_pid):
                    return '1', read_boot(sysctlbyname)

                with (patch.object(ctypes, 'get_errno', return_value=5),
                      patch.object(lifecycle_paths, '_native_identity', side_effect=native_identity)):
                    with self.assertRaisesRegex(owner_start.StartupRefused, 'startup_owner') as refused:
                        owner_start.NativeIdentity.current()
                self.assertIsInstance(refused.exception.__cause__, error_type)
                if error_type is OSError:
                    self.assertEqual(refused.exception.__cause__.errno, 5)
                self.assertEqual(calls, [False] if cut in ('size-error', 'zero-size', 'large-size')
                                 else [False, True])

    def test_native_boot_identity_matches_the_host_oracle(self):
        from relay_engine import owner_start

        if sys.platform == 'darwin':
            boot = subprocess.check_output(
                ['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'], encoding='ascii', timeout=1)
        else:
            self.assertEqual(sys.platform, 'linux')
            boot = Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii')
        self.assertEqual(owner_start.NativeIdentity.current().boot, str(UUID(boot.strip())))

    def test_reap_failed_start_kills_a_child_that_exceeds_the_deadline(self):
        from relay_engine import owner_start

        child = Mock()
        child.poll.return_value = None

        def wait(timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired('child', timeout)
            return -signal.SIGKILL

        child.wait.side_effect = wait
        with patch.object(owner_start.time, 'monotonic', side_effect=[0.0, 0.0, 5.0]):
            owner_start._reap_failed_start(child, owner_start._OwnerStop())
        child.send_signal.assert_called_once_with(signal.SIGTERM)
        child.kill.assert_called_once_with()
        self.assertEqual(child.wait.call_args.args, ())
        self.assertEqual(child.wait.call_args.kwargs, {})

    def test_reap_failed_start_preserves_a_child_exit_before_the_deadline(self):
        from relay_engine import owner_start

        child = Mock()
        child.poll.side_effect = [None, 0]
        child.wait.return_value = 0
        owner_start._reap_failed_start(child, owner_start._OwnerStop())
        child.send_signal.assert_called_once_with(signal.SIGTERM)
        child.kill.assert_not_called()

    def test_owner_start_child_takes_frame_project(self):
        from relay_engine import owner_start

        attempt = SimpleNamespace(selection=SimpleNamespace(
            root=Path('/test-store'), project=PROJECT, bridge_port=None),
            spawn=lambda launch: launch())
        expected = b'private idle frame'
        child = Mock()
        child.poll.return_value = 1
        inherited = []

        def launch(command, *, pass_fds, **_options):
            self.assertEqual(command, ['engine', 'serve', '--store-root', '/test-store'])
            inherited.append(os.dup(pass_fds[0]))
            self.addCleanup(os.close, inherited[0])
            return child

        def observe(*_args, **_options):
            self.assertEqual(os.read(inherited[0], len(expected)), expected)
            raise OSError('stop after observing inherited frame')

        with patch.object(owner_start, 'offer_child_start', side_effect=observe) as offer:
            with self.assertRaisesRegex(owner_start.StartupRefused, 'retirement-incomplete'):
                owner_start._run_child(attempt, expected, None, launch, owner_start._OwnerStop())
        offer.assert_called_once()

    def test_spawn_oserror_propagates_without_reaping(self):
        from relay_engine import owner_start

        attempt = SimpleNamespace(selection=SimpleNamespace(root=Path('/test-store'), project=PROJECT,
                                                            bridge_port=None),
                                  spawn=lambda launch: launch())
        failure = OSError('spawn failed')
        with patch.object(owner_start, '_reap_failed_start') as reap:
            with self.assertRaises(OSError) as raised:
                owner_start._run_child(attempt, b'frame', None, Mock(side_effect=failure),
                                       owner_start._OwnerStop())
        self.assertIs(raised.exception, failure)
        reap.assert_not_called()

    def test_post_spawn_oserror_reaps_and_refuses_retirement(self):
        from relay_engine import owner_start

        attempt = SimpleNamespace(selection=SimpleNamespace(root=Path('/test-store'), project=PROJECT,
                                                            bridge_port=None),
                                  spawn=lambda launch: launch())
        child = Mock()
        child.poll.return_value = None
        failure = OSError('post-spawn failure')
        stop = owner_start._OwnerStop()

        def launch(_command, *, pass_fds, **_options):
            # Keep the child's read end alive until the injected post-spawn cut.
            self.addCleanup(os.close, os.dup(pass_fds[0]))
            return child

        with (patch.object(owner_start, 'offer_child_start', side_effect=failure),
              patch.object(owner_start, '_reap_failed_start') as reap):
            with self.assertRaisesRegex(owner_start.StartupRefused, 'retirement-incomplete') as refused:
                owner_start._run_child(attempt, b'frame', None, launch, stop)
        self.assertIs(refused.exception.__cause__, failure)
        reap.assert_called_once_with(child, stop)

    def _assert_retirement_detail(self, error, *, branch, status, since_exit=None,
                                  since_forward=None, requested=False, **extra):
        self.assertEqual(str(error), 'retirement-incomplete')
        self.assertEqual(error.reason, 'retirement-incomplete')
        self.assertEqual(getattr(error, 'detail', None), {
            'branch': branch,
            'child_exit_status': status,
            'seconds_since_exit': since_exit,
            'seconds_since_forwarded_stop': since_forward,
            'stop_requested': requested,
            **extra,
        })

    def _retirement_collection_error(self, statuses, times, parts=(), *, stop=None):
        from relay_engine import owner_start

        child = Mock()
        child.poll.side_effect = statuses
        if stop is None:
            stop = owner_start._OwnerStop()
        with (patch.object(owner_start.time, 'monotonic', side_effect=times),
              patch.object(owner_start.time, 'sleep'),
              patch.object(owner_start.select, 'select', return_value=([23], [], [])),
              patch.object(owner_start.os, 'read', side_effect=parts),
              self.assertRaisesRegex(owner_start.StartupRefused, '^retirement-incomplete$') as refused):
            owner_start._collect_retirement(child, 23, stop)
        return refused.exception

    def test_retirement_details_pipe_eof_timeout(self):
        error = self._retirement_collection_error([0, 0], [2.0, 4.0], [b'partial'])
        self._assert_retirement_detail(error, branch='receipt-eof-timeout', status=0,
                                       since_exit=2.0)

    def test_retirement_details_forwarded_stop_timeout(self):
        from relay_engine import owner_start

        stop = owner_start._OwnerStop()
        stop.request()
        stop.forwarded_at = 3.0
        error = self._retirement_collection_error([None, None], [4.0, 9.0], [b''], stop=stop)
        self._assert_retirement_detail(error, branch='forwarded-stop-timeout', status='running',
                                       since_forward=6.0, requested=True)

    def test_retirement_details_oversize_receipt(self):
        from relay_engine import store_layout

        error = self._retirement_collection_error([None], [1.0],
                                                  [b'x' * (store_layout._IDLE_RECEIPT_LIMIT + 1)])
        self._assert_retirement_detail(error, branch='receipt-oversize', status='running')

    def test_retirement_details_nonzero_exit(self):
        error = self._retirement_collection_error([19], [1.0], [b''])
        self._assert_retirement_detail(error, branch='child-nonzero-exit', status=19,
                                       since_exit=0.0)

    def test_retirement_details_empty_receipt_after_success(self):
        error = self._retirement_collection_error([0], [1.0], [b''])
        self._assert_retirement_detail(error, branch='receipt-empty', status=0,
                                       since_exit=0.0)

    def _start_path_refusal(self, *, failure=None, stopped=False, collect_error=None):
        from relay_engine import owner_start

        attempt = SimpleNamespace(selection=SimpleNamespace(
            root=Path('/test-store'), project=PROJECT, bridge_port=None),
            spawn=lambda launch: launch())
        child = Mock()
        child.poll.return_value = None if stopped else 19
        stop = owner_start._OwnerStop()

        def launch(_command, *, pass_fds, **_options):
            self.addCleanup(os.close, os.dup(pass_fds[0]))
            if stopped:
                stop.request()
            return child

        @contextmanager
        def offer(*_args, **_options):
            if failure is not None:
                raise failure
            yield object()

        with (patch.object(owner_start.time, 'monotonic', return_value=7.0),
              patch.object(owner_start, 'offer_child_start', side_effect=offer),
              patch.object(owner_start, 'read_child_epoch', return_value=object()),
              patch.object(owner_start, '_collect_retirement', side_effect=collect_error),
              patch.object(owner_start, '_reap_failed_start'),
              self.assertRaisesRegex(owner_start.StartupRefused, '^retirement-incomplete$') as refused):
            owner_start._run_child(attempt, b'frame', None, launch, stop)
        return refused.exception

    def test_retirement_details_start_path_error(self):
        error = self._start_path_refusal(failure=OSError('path and environment must not print'))
        self._assert_retirement_detail(error, branch='start-path-error', status=19,
                                       since_exit=None, error_type='OSError')

    def test_retirement_details_keep_inner_startup_stopped_reason(self):
        error = self._start_path_refusal(stopped=True)
        self._assert_retirement_detail(error, branch='start-path-error', status='running',
                                       since_forward=0.0, requested=True, error_type='StartupRefused',
                                       inner_reason='startup-stopped')

    def test_retirement_details_keep_innermost_collection_branch(self):
        from relay_engine import owner_start

        inner = owner_start.StartupRefused('retirement-incomplete')
        inner.detail = {
            'branch': 'receipt-eof-timeout',
            'child_exit_status': 0,
            'seconds_since_exit': 2.0,
            'seconds_since_forwarded_stop': None,
            'stop_requested': False,
        }
        error = self._start_path_refusal(collect_error=inner)
        self.assertEqual(getattr(error, 'detail', None), inner.detail)
        self.assertIs(error.__cause__, inner)

    def test_retirement_details_cli_renders_one_line_only_for_retirement(self):
        from relay_engine import owner_start

        cli = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        args = SimpleNamespace(store_root='/test-store', project_id=PROJECT, initialize=False,
                               project_name=None, bridge_port=None)
        detail = {'branch': 'receipt-empty', 'child_exit_status': 0, 'seconds_since_exit': 0.0,
                  'seconds_since_forwarded_stop': None, 'stop_requested': False}

        def render(reason):
            error = owner_start.StartupRefused(reason)
            error.detail = detail
            stdout, stderr = io.StringIO(), io.StringIO()
            with (patch.object(owner_start, 'run_owner', side_effect=error),
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                self.assertEqual(cli['_run_selected_owner'](args), 1)
            self.assertEqual(stdout.getvalue(), '')
            return stderr.getvalue().splitlines(keepends=True)

        guidance = 'adt engine run: The original child’s stop could not be verified. Check the operator terminal.\n'
        lines = render('retirement-incomplete')
        self.assertEqual(lines[:1], [guidance])
        self.assertEqual(len(lines), 2)
        prefix = 'adt engine run: detail: '
        self.assertTrue(lines[1].startswith(prefix))
        self.assertEqual(json.loads(lines[1][len(prefix):]), detail)
        self.assertEqual(render('startup-stopped'), [
            'adt engine run: The selected Store could not be served (startup-stopped).\n',
        ])

    def test_production_birth_capability_matches_provider_signature(self):
        from relay_engine.store_layout import IncumbentGuard

        supported = getattr(IncumbentGuard, 'ACCEPTS_PRODUCTION_BIRTH', False) is True
        declared = 'consume_production_birth' in inspect.signature(IncumbentGuard._create_new).parameters
        self.assertEqual(supported, declared)

    def test_absent_or_non_boolean_birth_capability_refuses_before_calling_provider(self):
        from relay_engine import owner_start, store_layout

        for attributes in ({}, {'ACCEPTS_PRODUCTION_BIRTH': 1}):
            with self.subTest(attributes=attributes):
                # A matching signature makes this test distinguish the new capability check.
                def create_new(_root, _store, _project, *, kind, consume_production_birth):
                    self.fail('incapable provider was called')
                provider = type('Provider', (), {'_create_new': staticmethod(create_new), **attributes})
                with patch.object(store_layout, 'IncumbentGuard', provider):
                    with self.assertRaisesRegex(owner_start.StartupRefused, 'birth-provider-unavailable'):
                        owner_start.production_birth(None, None)

class InitializeReceiptDirectoriesTests(unittest.TestCase):
    class BirthReached(Exception):
        pass

    def setUp(self):
        from relay_engine import owner_start, store_layout

        self.startup = owner_start
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / '.adt'
        self.owner_dir = self.home / '.adt-owner'
        self.receipts = self.owner_dir / 'receipts'
        self.enterContext(patch.object(store_layout, 'production_root', return_value=self.root))
        self.authorize = Mock(side_effect=lambda selection: SimpleNamespace(selection=selection))
        self.birth = Mock(side_effect=self.BirthReached)
        self.launch = Mock()

    def run_owner(self, *, initialize=True):
        self.startup.run_owner(self.root, PROJECT, initialize=initialize,
                               project_name='Example' if initialize else None,
                               bridge_port=None, authorize=self.authorize,
                               launch=self.launch, birth_provider=self.birth, show=Mock())

    def assert_refused(self, *, initialize=True):
        with self.assertRaisesRegex(self.startup.StartupRefused, '^receipt-directory-unproved$'):
            self.run_owner(initialize=initialize)
        self.authorize.assert_not_called()
        self.birth.assert_not_called()
        self.launch.assert_not_called()
        self.assertFalse(self.root.exists())

    @contextmanager
    def receipt_umask(self, mask):
        previous = os.umask(mask)
        try:
            yield
        finally:
            os.umask(previous)

    @staticmethod
    def remove_created_directory(path):
        try:
            path.rmdir()
        except FileNotFoundError:
            pass

    def test_initialize_creates_owner_receipt_folders(self):
        for mask in (0o022, 0o277):
            with self.subTest(mask=oct(mask)), self.receipt_umask(mask), ExitStack() as cleanup:
                cleanup.callback(self.remove_created_directory, self.owner_dir)
                cleanup.callback(self.remove_created_directory, self.receipts)
                self.birth.reset_mock()
                with self.assertRaises(self.BirthReached):
                    self.run_owner()
                self.birth.assert_called_once()
                self.assertEqual(stat.S_IMODE(self.owner_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(self.receipts.stat().st_mode), 0o700)
                self.launch.assert_not_called()

    def test_initialize_creates_receipts_under_existing_owner_folder(self):
        self.owner_dir.mkdir(mode=0o700)
        before = self.owner_dir.stat()
        for mask in (0o022, 0o277):
            with self.subTest(mask=oct(mask)), self.receipt_umask(mask), ExitStack() as cleanup:
                cleanup.callback(self.remove_created_directory, self.receipts)
                self.birth.reset_mock()
                with self.assertRaises(self.BirthReached):
                    self.run_owner()
                self.birth.assert_called_once()
                self.assertTrue(os.path.samestat(before, self.owner_dir.stat()))
                self.assertEqual(stat.S_IMODE(self.receipts.stat().st_mode), 0o700)

    def test_initialize_keeps_existing_receipts_mode(self):
        self.owner_dir.mkdir(mode=0o700)
        self.receipts.mkdir(mode=0o700)
        self.receipts.chmod(0o500)
        before = self.receipts.stat()
        with self.assertRaises(self.BirthReached):
            self.run_owner()
        self.birth.assert_called_once()
        after = self.receipts.stat()
        self.assertTrue(os.path.samestat(before, after))
        self.assertEqual(stat.S_IMODE(after.st_mode), 0o500)

    def test_initialize_reuses_receipts_made_by_another_creator(self):
        self.owner_dir.mkdir(mode=0o700)
        native_mkdir = os.mkdir
        competitor = []

        def mkdir(name, mode=0o777, *, dir_fd=None):
            if name == 'receipts' and dir_fd is not None:
                native_mkdir(name, 0o500, dir_fd=dir_fd)
                competitor.append(os.stat(name, dir_fd=dir_fd, follow_symlinks=False))
            native_mkdir(name, mode, dir_fd=dir_fd)

        with (self.receipt_umask(0o022),
              patch.object(os, 'mkdir', side_effect=mkdir),
              self.assertRaises(self.BirthReached)):
            self.run_owner()
        self.birth.assert_called_once()
        self.assertEqual(len(competitor), 1)
        self.assertTrue(os.path.samestat(competitor[0], self.receipts.stat()))
        self.assertEqual(stat.S_IMODE(self.receipts.stat().st_mode), 0o500)

    def test_initialize_refuses_symlinked_owner_folders(self):
        target = self.home / 'target'
        target.mkdir(mode=0o700)
        self.owner_dir.symlink_to(target, target_is_directory=True)
        self.assert_refused()
        self.assertEqual(list(target.iterdir()), [])
        self.owner_dir.unlink()
        self.owner_dir.mkdir(mode=0o700)
        self.receipts.symlink_to(target, target_is_directory=True)
        self.assert_refused()
        self.assertEqual(list(target.iterdir()), [])

    def test_initialize_refuses_loose_owner_folder_modes(self):
        self.owner_dir.mkdir(mode=0o700)
        self.owner_dir.chmod(0o755)
        self.assert_refused()
        self.assertEqual(stat.S_IMODE(self.owner_dir.stat().st_mode), 0o755)
        self.assertFalse(self.receipts.exists())
        self.owner_dir.chmod(0o700)
        self.receipts.mkdir(mode=0o700)
        self.receipts.chmod(0o755)
        self.assert_refused()
        self.assertEqual(stat.S_IMODE(self.receipts.stat().st_mode), 0o755)

    def test_initialize_unsafe_home_creates_nothing(self):
        self.home.chmod(0o770)
        self.assert_refused()
        self.assertFalse(self.owner_dir.exists())
        self.assertFalse(self.receipts.exists())

    def test_restart_never_creates_owner_folders(self):
        self.assert_refused(initialize=False)
        self.assertFalse(self.owner_dir.exists())
        self.owner_dir.mkdir(mode=0o700)
        self.assert_refused(initialize=False)
        self.assertFalse(self.receipts.exists())


class OwnerStartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix='adt-start-', dir='/tmp')
        cls.addClassCleanup(scratch.cleanup)
        cls.base = Path(scratch.name).resolve()
        cls.key = cls.base / 'signer'
        subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(cls.key)],
                       check=True, capture_output=True, timeout=10)
        cls.pub = cls.key.with_suffix('.pub')
        cls.raw_key = installed_key(cls.pub, None)

    def setUp(self):
        runtime_home(self)
        spec = importlib.util.find_spec('relay_engine.owner_start')
        self.assertIsNotNone(spec, 'signed startup admission is missing')
        self.startup = importlib.import_module(spec.name)
        self.enterContext(patch.object(operator_terminal, '_installed_key', return_value=self.raw_key))
        self.enterContext(patch('relay_engine.store_layout.production_root', return_value=self.base / 'store'))
        self.selection = self.startup.StartSelection.checked(
            self.base / 'store', STORE, PROJECT, project_name='Example', initialize=True, bridge_port=0)
        self.owner = self.startup.NativeIdentity.current()

    def _reused_project_birth_entry(self, *, isolated, scope=None):
        from relay_engine import adt_cli, api_client, approval_seal, approvals, store_layout

        enter = self.enterContext if scope is None else scope.enter_context
        workspace = Path(enter(tempfile.TemporaryDirectory(dir=self.base))).resolve()
        old_root = workspace / 'original-store'
        root = workspace / 'new Store'
        seal_root = workspace / 'approval seal'
        project = str(uuid4())
        enter(patch.dict(os.environ, TMPDIR=str(workspace), XDG_RUNTIME_DIR=''))
        previous = self.startup.isolated_selection(
            old_root, project, seal_root=seal_root, initialize=True, project_name='Original')
        self.startup._isolated_birth(previous, str(uuid4()))
        repo = Path(__file__).resolve().parents[3]

        if isolated:
            runner = runpy.run_path(str(repo / 'tools' / 'isolated-start.py'))

            def invoke(selected):
                # The mirror preserves the source bytes but does not have .git.
                # Stub only the two checkout identity reads, not startup or birth.
                argv = ['--candidate', str(repo), '--head', 'a' * 40,
                        '--interpreter', str(Path(sys.executable).absolute()),
                        '--workspace', str(workspace), '--root', str(root),
                        '--seal-root', str(seal_root), '--project', selected,
                        '--initialize', '--project-name', 'New']
                with patch.object(subprocess, 'check_output', side_effect=['a' * 40 + '\n', b'']):
                    return runner['main'](argv)
        else:
            cli = runpy.run_path(str(repo / 'tools' / 'adt'))
            enter(patch.object(store_layout, 'production_root', return_value=root))
            enter(patch.object(approval_seal, 'production_root', return_value=seal_root))

            def authorize(selection):
                return self.startup.authorize_owner_start(
                    selection, self.owner, prove=self.sign, show=lambda _: None)

            enter(patch.dict(cli['_run_selected_owner'].__globals__,
                                        {'confirm_owner_start': authorize}))

            def invoke(selected):
                return adt_cli.main(['engine', 'run', '--initialize', '--store-root', str(root),
                                     '--project-id', selected, '--project-name', 'New'],
                                    groups=(cli['_engine_owner_group'](),))

        def capture(selected):
            stdout, stderr = io.StringIO(), io.StringIO()
            popen = subprocess.Popen
            children, ready_count, observers = [], [], []

            def observe(line, child):
                ready = api_client.read_ready_file(line)
                self.assertEqual(ready.pid, child.pid)
                ready_count.append(ready)
                child.send_signal(signal.SIGTERM)

            class IsolatedOutput(io.StringIO):
                def write(self, line):
                    if Path(line).name == 'ready.json':
                        observe(line, children[-1])
                    return super().write(line)

            if isolated:
                stdout = IsolatedOutput()

            def production_observer(child):
                try:
                    self.assertTrue(select.select([child.stdout], [], [], 10)[0],
                                    'production recovery did not publish readiness')
                    line = child.stdout.readline().strip()
                    self.assertTrue(line, 'production recovery exited before readiness')
                    observe(line, child)
                finally:
                    if child.poll() is None and not ready_count:
                        child.terminate()

            child_script = '''
import sys
from pathlib import Path
from unittest.mock import patch
from relay_engine import adt_cli, approval_seal, operator_terminal, store_layout
from relay_engine.tests.test_owner_start import installed_key

root, seal, pub, *args = sys.argv[1:]
with (patch.object(store_layout, 'production_root', return_value=Path(root)),
      patch.object(approval_seal, 'production_root', return_value=Path(seal)),
      patch.object(operator_terminal, '_installed_key', return_value=installed_key(Path(pub), None))):
    raise SystemExit(adt_cli.main(args))
'''
            with ThreadPoolExecutor(max_workers=1) as pool:
                def capture_child(command, **options):
                    if not any(Path(arg) == repo / 'tools' / 'adt' for arg in command[:5]):
                        return popen(command, **options)
                    if not isolated:
                        command = [sys.executable, '-B', '-c', child_script, str(root),
                                   str(seal_root), str(self.pub), *command[2:]]
                        options['stdout'] = subprocess.PIPE
                        options['text'] = True
                    child = popen(command, **options)
                    children.append(child)
                    if not isolated:
                        observers.append(pool.submit(production_observer, child))
                    return child

                try:
                    with (patch.object(subprocess, 'Popen', side_effect=capture_child),
                          redirect_stdout(stdout), redirect_stderr(stderr)):
                        try:
                            status = invoke(selected)
                        except approvals.RecordsFault as error:
                            # Preserve the unmapped isolated exception for the line assertion.
                            status = 1
                            print(repr(error), file=stderr)
                    for observer in observers:
                        observer.result(timeout=12)
                finally:
                    for child in children:
                        if child.poll() is None:
                            child.kill()
                        child.wait(timeout=5)
                        if child.stdout is not None:
                            child.stdout.close()
            return status, stdout.getvalue(), stderr.getvalue(), len(ready_count)

        return root, project, capture

    def test_birth_reused_project_prints_store_reverted(self):
        root, project, invoke = self._reused_project_birth_entry(isolated=False)
        status, stdout, stderr, ready = invoke(project)
        self.assertEqual((status, ready), (1, 0))
        self.assertIn(
            f'This computer already holds an approval record for project ID {project} from another Store. '
            f'Remove only the new Store folder at {root}. '
            'Run adt engine run --initialize again with a new project ID.',
            stderr,
        )
        self.assertEqual(stdout, '')

    def test_isolated_birth_reused_project_prints_store_reverted(self):
        root, project, invoke = self._reused_project_birth_entry(isolated=True)
        status, stdout, stderr, ready = invoke(project)
        self.assertEqual((status, ready), (1, 0))
        output = stdout + stderr
        self.assertIn(f'This computer already holds an approval record for project ID {project} from another Store.',
                      output)
        self.assertIn(f'Remove only the new Store folder at {root}.', output)
        self.assertIn('with a new project ID', output)
        self.assertNotIn('adt engine run --initialize', output)
        self.assertNotIn('choose a new Store path', output)

    def _follow_reused_project_remedy(self, root, invoke, response):
        from contextlib import closing
        from relay_engine import store_layout
        import shutil

        self.assertIn(f'Remove only the new Store folder at {root}.', response)
        self.assertIn('with a new project ID', response)
        shutil.rmtree(root)
        replacement = str(uuid4())
        status, stdout, stderr, ready = invoke(replacement)
        self.assertEqual((status, ready), (0, 1), stdout + stderr)
        with closing(store_layout.open_ledger(root, replacement)) as ledger:
            self.assertEqual(ledger.execute('SELECT project_id FROM approval_chains').fetchall(),
                             [(replacement,)])

    def test_birth_reused_project_line_step_starts(self):
        for isolated in (False, True):
            with self.subTest(isolated=isolated):
                # Restore fixture patches before issuing the other boot kind.
                with ExitStack() as scope:
                    root, project, invoke = self._reused_project_birth_entry(
                        isolated=isolated, scope=scope)
                    status, stdout, stderr, ready = invoke(project)
                    self.assertEqual((status, ready), (1, 0))
                    self._follow_reused_project_remedy(root, invoke, stdout + stderr)

    def test_birth_reused_project_then_remedy_starts(self):
        root, project, invoke = self._reused_project_birth_entry(isolated=False)
        status, stdout, stderr, ready = invoke(project)
        self.assertEqual((status, ready), (1, 0))
        self.assertIn(f'already holds an approval record for project ID {project}', stdout + stderr)
        status, stdout, stderr, ready = invoke(project)
        self.assertEqual((status, ready), (1, 0))
        self.assertIn('The interrupted first start created this Store, and it has no active project.',
                      stdout + stderr)
        self._follow_reused_project_remedy(root, invoke, stdout + stderr)

    def test_isolated_runner_scrubs_environment(self):
        repo = Path(__file__).resolve().parents[3]
        runner = runpy.run_path(str(repo / 'tools' / 'isolated-start.py'))
        caller = {'GIT_DIR': '/unused', 'GIT_INDEX_FILE': '/unused-index',
                  'ADT_READY_FILE': '/unused-ready', 'ADT_KEY_FILE': '/unused-key',
                  'ADT_SESSION_ID': 'unused', 'ADT_PRIVATE_OLD': 'unused',
                  'ADT_PRIVATE_IDLE_FD': '9999', 'TMPDIR': '/unused-tmp'}
        supplied = dict(caller, ADT_PRIVATE_IDLE_FD='11', ADT_PRIVATE_RETIREMENT_FD='12')
        interpreter = str(Path(sys.executable).absolute())
        with tempfile.TemporaryDirectory(dir=self.base) as temporary:
            workspace = Path(temporary)
            argv = ['--candidate', str(repo), '--head', 'a' * 40, '--interpreter', interpreter,
                    '--workspace', str(workspace), '--root', str(workspace / 'isolated'),
                    '--seal-root', str(workspace / 'seal'),
                    '--project', PROJECT, '--initialize', '--project-name', 'Fixture']
            def invoke(_root, _project, *, launch, **_):
                launch(['engine', 'serve'], env=supplied, pass_fds=(11, 12),
                       stdout=13, start_new_session=True)
                return 0
            evidence = io.StringIO()
            with (patch.dict(os.environ, caller),
                  patch.object(self.startup, 'run_isolated', side_effect=invoke),
                  patch.object(subprocess, 'check_output', side_effect=['a' * 40 + chr(10), b'']) as git,
                  patch.object(subprocess, 'Popen') as spawn,
                  redirect_stderr(evidence)):
                self.assertEqual(runner['main'](argv), 0)
            git_env = git.call_args_list[0].kwargs['env']
            self.assertEqual(git.call_args_list[1].kwargs['env'], git_env)
            self.assertEqual(git.call_args_list[1].args[0][-3:],
                             ['status', '--porcelain', '--untracked-files=all'])
            kwargs = spawn.call_args.kwargs
            child_env = kwargs['env']
            for name in caller.keys() - {'TMPDIR', 'ADT_PRIVATE_IDLE_FD'}:
                self.assertNotIn(name, child_env)
                self.assertNotIn(name, git_env)
            self.assertNotIn('ADT_PRIVATE_IDLE_FD', git_env)
            self.assertEqual({name: value for name, value in child_env.items()
                              if name.startswith('ADT_PRIVATE_')},
                             {'ADT_PRIVATE_IDLE_FD': '11', 'ADT_PRIVATE_RETIREMENT_FD': '12'})
            self.assertEqual(kwargs['pass_fds'], (11, 12))
            self.assertEqual(kwargs['stdout'], 13)
            self.assertEqual(spawn.call_args.args[0],
                             [interpreter, '-s', '-E', '-B', str(repo / 'tools' / 'adt'), 'engine', 'serve'])
            scratch = Path(child_env['TMPDIR'])
            self.assertEqual(scratch.parent, workspace)
            self.assertNotEqual(str(scratch), caller['TMPDIR'])
            self.assertIn(str(scratch), evidence.getvalue())
            self.assertTrue((workspace / '.adt-owner' / 'receipts').is_dir())

    def test_isolated_runner_requires_clean_candidate(self):
        original = Path(__file__).resolve().parents[3] / 'tools' / 'isolated-start.py'
        with tempfile.TemporaryDirectory(dir=self.base) as temporary:
            area = Path(temporary).resolve()
            candidate = area / 'candidate'
            tools = candidate / 'tools'
            tools.mkdir(parents=True)
            script = tools / original.name
            script.write_bytes(original.read_bytes())
            tracked = tools / 'tracked.py'
            tracked.write_text('# clean\n')
            env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
            def git(*args):
                return subprocess.check_output(
                    ['git', '-C', str(candidate), *args], env=env, text=True, timeout=10).strip()

            git('init', '-q')
            git('add', '--', 'tools')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                '-c', 'commit.gpgsign=false', '-c', 'core.hooksPath=/dev/null',
                'commit', '-qm', 'fixture')
            head = git('rev-parse', 'HEAD')
            runner = runpy.run_path(str(script))
            mutations = (('tracked', tracked, '# dirty\n'),
                         ('untracked', tools / 'untracked.py', '# untracked\n'))
            for case, changed, contents in mutations:
                with self.subTest(case=case):
                    workspace = area / case
                    workspace.mkdir(mode=0o700)
                    changed.write_text(contents)
                    self.assertEqual(git('rev-parse', 'HEAD'), head)
                    argv = ['--candidate', str(candidate), '--head', head, '--interpreter',
                            str(Path(sys.executable).absolute()), '--workspace', str(workspace),
                            '--root', str(workspace / 'isolated'), '--seal-root', str(workspace / 'seal'), '--project', PROJECT,
                            '--initialize', '--project-name', 'Fixture']
                    diagnostic = io.StringIO()
                    try:
                        with (patch.object(self.startup, 'run_isolated', return_value=0) as launch,
                              redirect_stderr(diagnostic)):
                            result = runner['main'](argv)
                        self.assertNotEqual(result, 0)
                        self.assertIn('candidate working tree is not clean', diagnostic.getvalue())
                        launch.assert_not_called()
                        self.assertFalse(list(workspace.iterdir()))
                    finally:
                        if case == 'tracked':
                            tracked.write_text('# clean\n')
                        else:
                            changed.unlink()
            workspace = area / 'clean'
            workspace.mkdir(mode=0o700)
            argv[argv.index('--workspace') + 1] = str(workspace)
            argv[argv.index('--root') + 1] = str(workspace / 'isolated')
            argv[argv.index('--seal-root') + 1] = str(workspace / 'seal')
            with (patch.object(self.startup, 'run_isolated', return_value=0) as launch,
                  redirect_stderr(io.StringIO())):
                self.assertEqual(runner['main'](argv), 0)
            launch.assert_called_once()
            self.assertEqual(git('status', '--porcelain', '--untracked-files=all'), '')

    def test_isolated_runner_real_child_ignores_caller_python_paths(self):
        from relay_engine import api_client, version

        original = Path(__file__).resolve().parents[2]
        python = str(Path(sys.executable).absolute())
        with tempfile.TemporaryDirectory(prefix='g12-', dir='/tmp') as scratch:
            area = Path(scratch).resolve()
            candidate, workspace, home, xdg = (area / name for name in ('c', 'w', 'h', 'x'))
            for folder in (workspace, home, xdg):
                folder.mkdir(mode=0o700)
            tools = candidate / 'tools'
            adapters = sorted(path.relative_to(original).as_posix()
                              for path in (original / 'adapters').glob('*.py'))
            for filename in (*version.ROSTER, *adapters, 'isolated-start.py'):
                dst = tools / filename
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes((original / filename).read_bytes())

            env = {name: value for name, value in os.environ.items()
                   if not name.startswith(('GIT_', 'PYTHON', 'ADT_PRIVATE_'))}
            env.update(HOME=str(home), TMPDIR=str(area), XDG_RUNTIME_DIR=str(xdg))
            def output(args, **kw):
                return subprocess.check_output(args, env=env, timeout=10, **kw)

            output(['git', '-C', str(candidate), 'init', '-q'])
            output(['git', '-C', str(candidate), 'add', '-f', '--', 'tools'])
            output(['git', '-C', str(candidate), '-c', 'user.name=Fixture',
                    '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                    '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'fixture'])
            head = output(['git', '-C', str(candidate), 'rev-parse', 'HEAD'], text=True).strip()

            user_site = Path(output([python, '-s', '-E', '-B', '-c',
                                     'import site; print(site.getusersitepackages())'],
                                    text=True).strip())
            self.assertTrue(user_site.is_relative_to(home))
            user_site.mkdir(parents=True)
            caller_path = area / 'caller'
            caller_path.mkdir()
            user_marker, path_marker = area / 'user-marker', area / 'path-marker'
            (user_site / 'g12_shadow.py').write_text(
                f'from pathlib import Path; Path({str(user_marker)!r}).touch()\n')
            (user_site / 'g12-shadow.pth').write_text('import g12_shadow\n')
            (caller_path / 'sitecustomize.py').write_text(
                f'from pathlib import Path; Path({str(path_marker)!r}).touch()\n')
            env['PYTHONPATH'] = str(caller_path)
            # Both canaries are active with an ordinary interpreter, but the
            # fixture's runner parent itself must not be the process that trips them.
            output([python, '-B', '-c', 'pass'])
            for marker in (user_marker, path_marker):
                self.assertTrue(marker.is_file())
                marker.unlink()

            root = workspace / 'root'
            argv = [python, '-s', '-E', '-B', str(tools / 'isolated-start.py'),
                    '--candidate', str(candidate), '--head', head, '--interpreter', python,
                    '--workspace', str(workspace), '--root', str(root), '--seal-root', str(workspace / 'seal'),
                    '--project', PROJECT,
                    '--initialize', '--project-name', 'Flag witness']
            with subprocess.Popen(argv, cwd=area, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as parent:
                signalled = False
                try:
                    self.assertTrue(select.select([parent.stdout], [], [], 30)[0],
                                    'real isolated child did not publish readiness')
                    line = parent.stdout.readline()
                    if not line:
                        self.fail(parent.stderr.read().decode(errors='replace'))
                    ready = api_client.read_ready_file(os.fsdecode(line.strip()))
                    self.assertTrue(Path(ready.socket).is_relative_to(workspace / '.adt-runtime'))
                    registry, digest = api_client._registry_and_digest()
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client_socket:
                        client_socket.settimeout(5)
                        client_socket.connect(ready.socket)
                        client = api_client.ApiClient(client_socket, registry, digest)
                        reply = client._discover(ready, deadline=time.monotonic() + 5)
                    self.assertEqual(reply['store_kind'], 'isolated')
                    os.kill(ready.pid, signal.SIGTERM)
                    signalled = True
                finally:
                    if not signalled and parent.poll() is None:
                        parent.terminate()
                    try:
                        stopped, diagnostic = parent.communicate(timeout=12)
                    except subprocess.TimeoutExpired:
                        parent.kill()
                        parent.communicate(timeout=5)
                        raise
            self.assertEqual(parent.returncode, 0, diagnostic.decode(errors='replace'))
            self.assertIn(b'verified restart receipt was retained', stopped)
            self.assertFalse(Path(ready.path).exists())
            self.assertFalse(Path(ready.socket).exists())
            # The caller's runtime bases gain nothing: the child's base is inside the workspace.
            self.assertFalse((home / '.adt').exists())
            self.assertEqual(list(xdg.iterdir()), [])
            self.assertFalse(user_marker.exists(), 'real child loaded the scratch user-site shadow')
            self.assertFalse(path_marker.exists(), 'real child loaded the caller PYTHONPATH')
            records = [json.loads(line) for line in diagnostic.splitlines() if line.startswith(b'{')]
            [launch] = [entry['launch_argv'] for entry in records if 'launch_argv' in entry]
            self.assertEqual(launch, [python, '-s', '-E', '-B', str(tools / 'adt'),
                                      'engine', 'serve', '--store-root', str(root), '--seal-root', str(workspace / 'seal')])
            self.assertFalse(list(tools.rglob('__pycache__')))
            print(json.dumps({'g12_flags_witness': {'child': ready.pid, 'store_kind': reply['store_kind'],
                              'flags': launch[1:4], 'scratch_user_site': 'ignored',
                              'caller_pythonpath': 'ignored', 'bytecode': 'none',
                              'parent_exit': parent.returncode, 'runtime_removed': True}},
                             sort_keys=True), flush=True)

    def test_isolated_runtime_base_in_workspace(self):
        from relay_engine import lifecycle_paths

        isolated = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'isolated-start.py'),
                                  run_name='isolated_start')
        with tempfile.TemporaryDirectory(prefix='ib-', dir='/tmp') as scratch:
            area = Path(scratch).resolve()
            workspace, home, xdg = area / 'w', area / 'h', area / 'x'
            runtime = workspace / '.adt-runtime'
            for folder in (workspace, runtime, home, xdg):
                folder.mkdir(mode=0o700)
            caller = {'HOME': str(home), 'XDG_RUNTIME_DIR': str(xdg), 'PATH': os.environ.get('PATH', '')}
            for platform in ('darwin', 'linux'):
                with self.subTest(platform=platform):
                    child = isolated['_child_environment'](caller, {}, scratch=str(area), runtime=runtime,
                                                           platform=platform)

                    def folder(environment):
                        return Path(lifecycle_paths.runtime_dir(STORE, platform=platform, environ=environment,
                                                                home=environment['HOME']))

                    self.assertTrue(folder(child).is_relative_to(runtime))
                    # Control: the caller's own environment names a base outside the workspace.
                    self.assertFalse(folder(caller).is_relative_to(workspace))
                    self.assertEqual(caller['HOME'], str(home))
                    self.assertEqual(caller['XDG_RUNTIME_DIR'], str(xdg))

    def test_isolated_socket_path_too_long(self):
        from relay_engine import owner_start

        repo = Path(__file__).resolve().parents[3]
        isolated = runpy.run_path(str(repo / 'tools' / 'isolated-start.py'), run_name='isolated_start')
        with tempfile.TemporaryDirectory(prefix='il-', dir='/tmp') as scratch:
            deep = Path(scratch).resolve() / ('w' * 90)
            deep.mkdir(mode=0o700)
            argv = ['--candidate', str(repo), '--interpreter', str(Path(sys.executable).absolute()),
                    '--workspace', str(deep), '--root', str(deep / 'root'), '--seal-root', str(deep / 'seal'),
                    '--project', PROJECT, '--initialize', '--project-name', 'Bound witness', '--head', '0' * 40]
            def git(argv, **kwargs):
                # A clean candidate at the granted head, so main reaches the runtime check.
                return '0' * 40 if 'rev-parse' in argv else b''

            # Control: a main that skips the check goes on to the launch, which this stand-in refuses loudly.
            with (patch.object(subprocess, 'check_output', side_effect=git),
                  patch.object(owner_start, 'run_isolated', side_effect=AssertionError('went past the bound')),
                  redirect_stderr(io.StringIO()) as err):
                self.assertEqual(isolated['main'](argv), 1)
            [status] = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith('{')]
            self.assertEqual(status, {'reason': f'the engine socket path under the workspace {deep} would be too '
                                                'long; use a shorter workspace path'})

    def test_isolated_runtime_base_must_be_private(self):
        isolated = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'isolated-start.py'),
                                  run_name='isolated_start')
        with tempfile.TemporaryDirectory(prefix='ip-', dir='/tmp') as scratch:
            area = Path(scratch).resolve()
            workspace, home = area / 'w', area / 'h'
            runtime = workspace / '.adt-runtime'
            for folder in (workspace, runtime, home):
                folder.mkdir(mode=0o700)
            caller = {'HOME': str(home), 'PATH': os.environ.get('PATH', '')}
            isolated['_check_runtime_base'](runtime, workspace, caller, platform='linux')
            # On Linux a runtime base that is not private makes lifecycle_paths fall back to the caller's HOME.
            runtime.chmod(0o755)
            with self.assertRaises(ValueError) as refused:
                isolated['_check_runtime_base'](runtime, workspace, caller, platform='linux')
            self.assertEqual(str(refused.exception),
                             f"the runtime folder {runtime} cannot be the engine's runtime base; "
                             'it must be a folder of your own with mode 0700')

    def test_isolated_runtime_check_with_home_unset(self):
        from relay_engine import lifecycle_paths

        isolated = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'isolated-start.py'),
                                  run_name='isolated_start')
        with tempfile.TemporaryDirectory(prefix='iu-', dir='/tmp') as scratch:
            workspace = Path(scratch).resolve() / 'w'
            runtime = workspace / '.adt-runtime'
            fallback = Path(scratch).resolve() / 'passwd-home'
            for folder in (workspace, runtime, fallback):
                folder.mkdir(mode=0o700)
            caller = {'PATH': os.environ.get('PATH', '')}
            environment = {name: value for name, value in os.environ.items() if name != 'HOME'}
            expanduser = os.path.expanduser

            def home_from_passwd(path):
                # With HOME unset, '~' comes from the password database; a fixture home stands in for it.
                return str(fallback) if path == '~' else expanduser(path)

            with (patch.dict(os.environ, environment, clear=True),
                  patch.object(os.path, 'expanduser', side_effect=home_from_passwd)):
                isolated['_check_runtime_base'](runtime, workspace, caller, platform='linux')
                # Not private: the child falls back to the home the password database gives.
                runtime.chmod(0o755)
                child = isolated['_child_environment'](caller, {}, scratch=str(workspace), runtime=runtime,
                                                       platform='linux')
                self.assertNotIn('HOME', child)
                expected = lifecycle_paths.socket_path(STORE, platform='linux', environ=child,
                                                       home=os.path.expanduser('~'))
                self.assertTrue(Path(expected).is_relative_to(fallback))
                with self.assertRaises(ValueError) as refused:
                    isolated['_check_runtime_base'](runtime, workspace, caller, platform='linux')
                self.assertEqual(str(refused.exception),
                                 f"the runtime folder {runtime} cannot be the engine's runtime base; "
                                 'it must be a folder of your own with mode 0700')
                # Control: the indexed form ends in a KeyError, not a sentence.
                with self.assertRaises(KeyError):
                    lifecycle_paths.socket_path(STORE, platform='linux', environ=child, home=child['HOME'])

    def test_isolated_runner_not_shipped(self):
        from relay_engine import version
        repo = Path(__file__).resolve().parents[3]
        self.assertTrue((repo / 'tools' / 'isolated-start.py').is_file())
        inventory = runpy.run_path(str(repo / 'tools' / 'generate-plugins.py'))
        for paths in (inventory['TOOLS_SET'], inventory['ENGINE_SET'], version.ROSTER):
            self.assertFalse(any(Path(path).name == 'isolated-start.py' for path in paths))
        from relay_engine import adt_cli
        cli = runpy.run_path(str(repo / 'tools' / 'adt'))
        parser = adt_cli._parser((cli['_engine_owner_group'](),))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(['engine', 'isolated-start'])

    def sign(self, message):
        return subprocess.run(['/usr/bin/ssh-keygen', '-Y', 'sign', '-f', str(self.key),
                               '-n', 'adt-terminal-check-v1'], input=message, check=True,
                              capture_output=True, timeout=10).stdout

    def authorize(self, prover=None, now=ISSUED, selection=None, owner=None):
        with patch.object(self.startup, '_clock_ns', side_effect=[ISSUED, now]):
            return self.startup.authorize_owner_start(
                selection or self.selection, owner or self.owner, prove=prover or self.sign,
                show=lambda line: self.assertTrue(
                    'initialize' in line.lower() and str(self.selection.root) in line and
                    PROJECT in line and 'Example' in line))

    def exchange(self, attempt, *, child_clock=ISSUED, wrong_parent=False):
        with self.startup.startup_listener() as (listener, path):
            with patch.object(self.startup, '_clock_ns', return_value=ISSUED):
                child = attempt.spawn(lambda: subprocess.Popen(
                    [sys.executable, __file__, str(path), str(self.pub), str(self.selection.root),
                     str(child_clock), str(int(wrong_parent))],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ))
            try:
                try:
                    with self.startup.offer_child_start(
                        listener, child, attempt, deadline=time.monotonic() + 5
                    ):
                        output, stderr = child.communicate(timeout=6)
                except self.startup.StartupRefused as error:
                    if not wrong_parent:
                        raise
                    self.assertIn(error.reason, ('startup_peer', 'startup_frame'))
                    output, stderr = child.communicate(timeout=6)
                self.assertEqual((child.returncode, stderr), (0, ''), output)
                return output.strip()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=5)

    def _slow_healthy_start(self, *, isolated, never_answers=False):
        from relay_engine import api_client, store_layout

        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='slow-', dir='/tmp'))).resolve()
        root = base / 'store'
        receipts = base / '.adt-owner' / 'receipts'
        receipts.parent.mkdir(mode=0o700)
        receipts.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, TMPDIR=str(base), XDG_RUNTIME_DIR=''))
        if not isolated:
            self.enterContext(patch.object(store_layout, 'production_root', return_value=root))

        child_program = '''
import sys, time
from pathlib import Path
from unittest.mock import patch
from relay_engine import adt_cli, approval_seal, operator_terminal, store_layout
from relay_engine.tests.test_owner_start import installed_key

mode, root, pub, delay, *command = sys.argv[1:]
# Delay before creating the signed session or publishing readiness.
time.sleep(int(delay))
if mode == 'isolated':
    raise SystemExit(adt_cli.main(command))
with (patch.object(store_layout, 'production_root', return_value=Path(root)),
      patch.object(approval_seal, 'production_root',
                   return_value=(Path(root).parent / 'served-seal').resolve()),
      patch.object(operator_terminal, '_installed_key', return_value=installed_key(Path(pub), None))):
    raise SystemExit(adt_cli.main(command))
'''
        mode = 'isolated' if isolated else 'production'
        children = []
        observers = []
        ready_paths = []

        def serve_and_stop(path, child):
            ready = api_client.read_ready_file(os.fsdecode(path))
            registry, digest = api_client._registry_and_digest()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                channel.settimeout(5)
                channel.connect(ready.socket)
                client = api_client.ApiClient(channel, registry, digest)
                reply = client._discover(ready, deadline=time.monotonic() + 5)
            self.assertEqual(reply['store_kind'], mode)
            self.assertEqual(ready.pid, child.pid)
            ready_paths.append(Path(ready.path))

        def observe_owner(child):
            try:
                self.assertTrue(select.select([child.stdout], [], [], 25)[0],
                                'slow production child did not publish readiness')
                path = child.stdout.readline().strip()
                self.assertTrue(path, 'slow production child exited before readiness')
                serve_and_stop(path, child)
            finally:
                if child.poll() is None:
                    child.terminate()

        def show(line):
            if Path(line).name == 'ready.json':
                serve_and_stop(line, children[-1])
                children[-1].terminate()

        with ThreadPoolExecutor(max_workers=1) as observer:
            def launch(command, **options):
                if not isolated:
                    options['stdout'] = subprocess.PIPE
                child = subprocess.Popen([sys.executable, '-B', '-c', child_program, mode,
                                          str(root), str(self.pub),
                                          '60' if never_answers else '3', *command], **options)
                children.append(child)
                if not isolated:
                    self.addCleanup(child.stdout.close)
                    if not never_answers:
                        observers.append(observer.submit(observe_owner, child))
                return child

            def run_parent():
                if isolated:
                    return self.startup.run_isolated(root, PROJECT, seal_root=root.parent / 'seal', initialize=True, project_name='Example',
                                                     launch=launch, show=show)

                def authorize(selection):
                    return self.startup.authorize_owner_start(
                        selection, self.owner, prove=self.sign, show=lambda _: None)

                return self.startup.run_owner(root, PROJECT, initialize=True, project_name='Example',
                                              bridge_port=None, authorize=authorize, launch=launch,
                                              birth_provider=synthetic_birth, show=show)

            if never_answers:
                with (patch.object(self.startup, '_START_SECONDS', 1),
                      self.assertRaisesRegex(self.startup.StartupRefused, '^retirement-incomplete$') as refused):
                    run_parent()
                self.assertEqual(refused.exception.detail['inner_reason'], 'startup_timeout')
                [child] = children
                self.assertEqual(child.returncode, -signal.SIGTERM)
                self.assertFalse(ready_paths)
                return

            status = run_parent()
            for observed in observers:
                observed.result()

        self.assertEqual(status, 0)
        self.assertEqual(children[0].returncode, 0)
        [ready_path] = ready_paths
        self.assertFalse(ready_path.exists())
        receipt = receipts / self.startup._receipt_name(root, PROJECT)
        idle, proof = store_layout._decode_idle_receipt(receipt.read_bytes())
        self.assertEqual((idle.project, proof.kind), (PROJECT, 'retirement'))
        with store_layout.IncumbentGuard.acquire(root, expected_lock=idle.lock) as guard:
            guard.verify_idle(idle, proof)

    def test_slow_healthy_owner_start_serves(self):
        self._slow_healthy_start(isolated=False)

    def test_slow_healthy_isolated_start_serves(self):
        self._slow_healthy_start(isolated=True)

    def test_silent_owner_child_times_out_and_is_reaped(self):
        self._slow_healthy_start(isolated=False, never_answers=True)

    def test_silent_isolated_child_times_out_and_is_reaped(self):
        self._slow_healthy_start(isolated=True, never_answers=True)

    def test_production_path_unchanged(self):
        attempt = self.authorize()
        launch = Mock()
        authorize = Mock()
        with self.assertRaisesRegex(self.startup.StartupRefused, '^startup_selection$'):
            self.startup.run_owner(self.base / 'isolated', PROJECT, initialize=True,
                                   project_name='Example', bridge_port=None, authorize=authorize,
                                   launch=launch, show=Mock())
        authorize.assert_not_called()
        launch.assert_not_called()

        # No existing, valid attempt may mean no launch, even with an inert launcher.
        with self.assertRaises((AttributeError, self.startup.StartupRefused)):
            self.startup._run_child(SimpleNamespace(selection=self.selection), b'frame', None,
                                    launch, self.startup._OwnerStop())
        self.assertEqual(launch.call_count, 0)

        @contextmanager
        def offer(listener, child, used, **kwargs):
            self.assertIs(used, attempt)
            yield object()

        child = Mock()
        child.poll.return_value = 1
        def launch_inert(command, *, pass_fds, **kwargs):
            reader = os.dup(pass_fds[0])
            self.addCleanup(os.close, reader)
            return child

        launch.side_effect = launch_inert
        idle = object()
        with (patch.object(self.startup, '_clock_ns', return_value=ISSUED),
              patch.object(self.startup, 'offer_child_start', offer),
              patch.object(self.startup, 'read_child_epoch',
                           side_effect=self.startup.StartupRefused('startup_witness')) as epoch,
              patch.object(self.startup, '_collect_retirement') as collect):
            with self.assertRaisesRegex(self.startup.StartupRefused, '^retirement-incomplete$') as exc:
                self.startup._run_child(attempt, b'frame', idle, launch, self.startup._OwnerStop())
        launch.assert_called_once()
        self.assertIn('ADT_PRIVATE_START_SOCKET', launch.call_args.kwargs['env'])
        epoch.assert_called_once()
        self.assertIs(epoch.call_args.kwargs['idle'], idle)
        collect.assert_not_called()
        self.assertEqual(exc.exception.detail['inner_reason'], 'startup_witness')

    def test_isolated_existing_leaf_maps_to_startup_selection(self):
        with tempfile.TemporaryDirectory() as scratch:
            workspace = Path(scratch).resolve()
            (workspace / '.adt-owner' / 'receipts').mkdir(mode=0o700, parents=True)
            (workspace / '.adt-owner').chmod(0o700)
            root = workspace / 'selected'
            selection = self.startup.isolated_selection(root, PROJECT, seal_root=root.parent / 'seal', initialize=True, project_name='Example')
            root.mkdir(mode=0o700)
            with self.assertRaisesRegex(self.startup.StartupRefused, '^startup_selection$'):
                self.startup._isolated_birth(selection, STORE)
            self.assertEqual(list(root.iterdir()), [])

    def test_isolated_restart_requires_its_receipt(self):
        with tempfile.TemporaryDirectory() as scratch:
            workspace = Path(scratch).resolve()
            receipts = workspace / '.adt-owner' / 'receipts'
            receipts.mkdir(mode=0o700, parents=True)
            receipts.parent.chmod(0o700)
            root = workspace / 'selected'
            root.mkdir(mode=0o700)
            selection = self.startup.isolated_selection(root, PROJECT, seal_root=root.parent / 'seal', initialize=False, project_name=None)
            with self.assertRaisesRegex(self.startup.StartupRefused, '^receipt-missing$'):
                self.startup._isolated_restart(selection)

            other = workspace / 'other'
            foreign = self.startup.isolated_selection(other, PROJECT, seal_root=other.parent / 'seal', initialize=True, project_name='Other')
            frame = self.startup._isolated_birth(foreign, STORE)
            receipt_path = receipts / self.startup._receipt_name(root, PROJECT)
            receipt_path.touch(mode=0o600)
            receipt_path.write_bytes(frame)
            before = receipt_path.stat()
            with self.assertRaisesRegex(self.startup.StartupRefused, '^receipt-unproved$'):
                self.startup._isolated_restart(selection)
            self.assertTrue(os.path.samestat(before, receipt_path.stat()))
            self.assertEqual(receipt_path.read_bytes(), frame)
            self.assertEqual(list(root.iterdir()), [])

    def test_receipt_core_keeps_production_checks(self):
        other = replace(self.selection, root=self.base / 'isolated')
        with (patch.object(self.startup, '_selected_frame',
                           side_effect=AssertionError('receipt parsed before production selection')),
              patch.object(self.startup, '_read_selected_receipt',
                           side_effect=AssertionError('receipt read before production selection'))):
            with self.assertRaisesRegex(self.startup.StartupRefused, '^startup_selection$'):
                self.startup.read_owner_receipt(other)
            with self.assertRaisesRegex(self.startup.StartupRefused, '^startup_selection$'):
                self.startup.retain_owner_receipt(other, b'fixture')

    def test_owner_bad_proof_has_no_mutation_or_spawn(self):
        consume, spawn = Mock(), Mock()
        with self.assertRaisesRegex(self.startup.StartupRefused, 'bad_signature'):
            attempt = self.authorize(lambda message: self.sign(message + b'changed'))
            attempt.consume_birth(consume)
            attempt.spawn(spawn)
        self.assertFalse(self.selection.root.exists())
        consume.assert_not_called()
        spawn.assert_not_called()

    def test_child_refuses_replayed_or_wrong_owner_startup(self):
        attempt = self.authorize()
        self.assertEqual(self.exchange(attempt), 'accepted')
        with self.assertRaisesRegex(self.startup.StartupRefused, 'startup_used'):
            self.exchange(attempt)
        wrong_boot = self.owner._replace(boot=str(UUID(int=3)))
        with self.assertRaisesRegex(self.startup.StartupRefused, 'startup_owner'):
            self.authorize(owner=wrong_boot)

        attempt = self.authorize()
        self.assertEqual(self.exchange(attempt, wrong_parent=True), 'startup_peer')

        changed_selection = replace(self.selection, bridge_port=15)
        attempt = self.authorize(selection=changed_selection)
        self.assertEqual(self.exchange(attempt), 'startup_selection')
        self.assertFalse(self.selection.root.exists())

    def test_signed_startup_expiry_at_each_consumption_cut(self):
        attempt = self.authorize(now=EXPIRES - 1)
        with self.assertRaisesRegex(self.startup.StartupRefused, 'startup_expired'):
            self.authorize(now=EXPIRES)
        self.assertEqual(self.exchange(attempt, child_clock=EXPIRES - 1), 'accepted')
        self.assertEqual(self.exchange(self.authorize(), child_clock=EXPIRES), 'startup_expired')
        for cut in ('consume_birth', 'spawn'):
            with self.subTest(cut=cut):
                for now, allowed in ((EXPIRES - 1, True), (EXPIRES, False)):
                    attempt = self.authorize()
                    operation = Mock(return_value='reached')
                    with patch.object(self.startup, '_clock_ns', return_value=now):
                        if allowed:
                            self.assertEqual(getattr(attempt, cut)(operation), 'reached')
                            operation.assert_called_once()
                        else:
                            with self.assertRaisesRegex(self.startup.StartupRefused, 'startup_expired'):
                                getattr(attempt, cut)(operation)
                            operation.assert_not_called()
        self.assertFalse(self.selection.root.exists())

    def test_monotonic_encoding_is_exact_and_bounded(self):
        attempt = self.authorize(now=EXPIRES - 1)
        self.assertEqual(attempt.arguments['issued_monotonic_ns'], str(ISSUED))
        self.assertEqual(attempt.arguments['expires_monotonic_ns'], str(EXPIRES))
        changed = {**attempt.arguments, 'issued_monotonic_ns': str(ISSUED + 1),
                   'expires_monotonic_ns': str(EXPIRES + 1)}
        variant = operator_terminal.build_message(
            'engine_start', changed, store_id=STORE, value=attempt.value)
        self.assertNotEqual(variant, attempt.message)
        with self.assertRaisesRegex(operator_terminal.OperatorCheckRefused, 'bad_signature'):
            operator_terminal._principal_after_verify(variant, attempt.signature)

        for bad in (ISSUED, True, '', '+1', '-1', '01', '１', '1\n', '9' * 20, str(2**63)):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                self.startup.StartupRefused, 'startup_clock'
            ):
                self.startup._clock_bounds({**attempt.arguments, 'issued_monotonic_ns': bad})
        with self.assertRaisesRegex(self.startup.StartupRefused, 'startup_clock'):
            self.startup._clock_bounds({'issued_monotonic_ns': str(2**63 - 120),
                                        'expires_monotonic_ns': str(2**63 - 1)})

    def test_native_identity_lookup_failure_is_a_startup_refusal(self):
        failure = OSError('native lookup failed')
        with patch.object(self.startup.lifecycle_paths, '_native_identity', side_effect=failure):
            with self.assertRaisesRegex(self.startup.StartupRefused, 'startup_owner') as refused:
                self.startup.NativeIdentity.current()
        self.assertIs(refused.exception.__cause__, failure)

    def test_native_filesystem_identity_is_encoded_losslessly(self):
        wide_identity = (2**53 + 1, 2**64 - 1)
        with patch.object(self.startup, '_selection_identity', return_value=wide_identity):
            attempt = self.authorize(selection=replace(self.selection, identity=wide_identity))
        self.assertEqual(attempt.arguments['identity'], [str(value) for value in wide_identity])


    def test_production_birth_invokes_the_real_provider_with_a_single_checked_claim(self):
        from relay_engine import approval_seal, store_layout

        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            root = Path(directory).resolve() / 'store'
            with (patch.object(store_layout, 'production_root', return_value=root),
                  patch.object(approval_seal, 'production_root',
                               return_value=(root.parent / 'birth-seal').resolve()),
                  patch.object(self.startup, '_clock_ns', return_value=ISSUED)):
                selection = self.startup.StartSelection.checked(
                    root, STORE, PROJECT, initialize=True, project_name='Example', bridge_port=None)
                attempt = self.startup.authorize_owner_start(
                    selection, self.owner, prove=self.sign, show=lambda _: None)
                consume = Mock(wraps=attempt.consume_production_birth)
                frame = self.startup.production_birth(selection, consume)
                consume.assert_called_once_with(root, STORE, PROJECT, selection.identity)
                idle, proof = store_layout._decode_idle_receipt(frame)
                self.assertEqual((idle.store, idle.project, proof.kind), (STORE, PROJECT, 'retirement'))
                with self.assertRaisesRegex(store_layout.LayoutFault, 'birth-unproved'):
                    attempt.consume_production_birth(root, STORE, PROJECT, selection.identity)

    def test_birth_installs_seal_for_arm_and_materialize(self):
        from relay_engine import approval_seal, store_layout
        home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        root, seal_root = home / 'store', home / 'seal'
        self.enterContext(patch.object(store_layout, 'production_root', return_value=root))
        self.enterContext(patch.object(approval_seal, 'production_root', return_value=seal_root))
        selection = self.startup.StartSelection.checked(
            root, STORE, PROJECT, initialize=True, project_name='Example')
        guard_type = store_layout.IncumbentGuard
        arm, materialize = guard_type.arm, guard_type._materialize_birth
        observations = []

        def observe_arm(guard, *args):
            observations.append(('arm', approval_seal._service))
            return arm(guard, *args)

        def observe_materialize(guard, *args, **kwargs):
            observations.append(('materialize', approval_seal._service))
            return materialize(guard, *args, **kwargs)

        self.assertIsNone(approval_seal._service)
        with (patch.object(guard_type, 'arm', observe_arm),
              patch.object(guard_type, '_materialize_birth', observe_materialize)):
            self.startup.production_birth(selection, lambda *_: None)
        self.assertEqual([phase for phase, _ in observations], ['arm', 'materialize'])
        self.assertIsInstance(observations[0][1], approval_seal.SealService)
        self.assertIs(observations[0][1], observations[1][1])
        self.assertEqual(observations[0][1].folder.root, seal_root)
        self.assertIsNone(approval_seal._service)

    def test_birth_seal_error_mapping(self):
        from relay_engine import approval_seal, store_layout
        for failure, expected in (
            (approval_seal.SealUnusable('fixture', None), 'birth-seal-unusable'),
            (RuntimeError('seal_already_installed'), 'birth-seal-unusable'),
            (RuntimeError('unrelated'), 'unrelated'),
        ):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp) / 'store'
                with (patch.object(store_layout, 'production_root', return_value=root),
                      patch.object(approval_seal, 'install', side_effect=failure),
                      patch.object(store_layout.IncumbentGuard, '_materialize_birth', autospec=True,
                                   side_effect=store_layout.IncumbentGuard._materialize_birth) as materialize):
                    selection = self.startup.StartSelection.checked(
                        root, STORE, PROJECT, initialize=True, project_name='Example')
                    outcome = RuntimeError if expected == 'unrelated' else self.startup.StartupRefused
                    consume = Mock()
                    with self.assertRaisesRegex(outcome, '^' + expected + '$') as raised:
                        self.startup.production_birth(selection, consume)
                    if outcome is RuntimeError:
                        self.assertIs(raised.exception, failure)
                    materialize.assert_not_called()
                    consume.assert_not_called()
                    self.assertFalse(root.exists())

    def test_seal_root_rule_refuses_without_writing(self):
        from relay_engine import approval_seal, store_layout
        resolve = approval_seal.resolve_seal_root
        with tempfile.TemporaryDirectory(dir=self.base) as tmp:
            home = Path(tmp)
            production, prod_seal = home / 'production', home / 'production-seal'
            isolated, seal = home / 'isolated', home / 'isolated-seal'
            alias = home / 'alias'
            alias.symlink_to(prod_seal)
            with (patch.object(store_layout, 'production_root', return_value=production),
                  patch.object(approval_seal, 'production_root', return_value=prod_seal)):
                self.assertEqual(resolve(production), prod_seal)
                self.assertEqual(resolve(isolated, seal), seal)
                for requested in (None, 'relative', isolated, prod_seal, alias,
                                  isolated / 'nested-seal', isolated.parent,
                                  home / 'absent' / '..' / 'bad'):
                    with self.subTest(requested=requested):
                        with self.assertRaisesRegex(ValueError, '^seal_root_required$'):
                            resolve(isolated, requested)
                with self.assertRaisesRegex(ValueError, '^seal_root_not_allowed$'):
                    resolve(production, seal)
            self.assertEqual(list(home.iterdir()), [alias])

    def test_install_helper_installs_fresh_service_and_releases_it(self):
        from relay_engine import approval_seal
        root = self.base / 'unused-seal'
        clock, report = Mock(return_value=913), Mock()
        runtime_ids = []
        for _ in range(2):
            with approval_seal.install_for_root(root, clock_ms=clock, report=report) as service:
                self.assertIs(approval_seal._installed(), service)
                self.assertEqual(service.folder.root, root)
                self.assertIs(service.clock_ms, clock)
                self.assertIs(service.report, report)
                runtime_ids.append(service.runtime_instance_id)
                with self.assertRaisesRegex(RuntimeError, '^seal_already_installed$'):
                    with approval_seal.install_for_root(root, clock_ms=clock, report=report):
                        self.fail('nested install succeeded')
                self.assertIs(approval_seal._installed(), service)
            self.assertIsNone(approval_seal._service)
        self.assertNotEqual(*runtime_ids)
        self.assertFalse(root.exists())

    def test_owner_birth_consume_matches_signed_parent_and_leaf(self):
        from relay_engine import store_layout

        root = self.selection.root
        expected = self.selection.identity
        directory = root.parent / '.adt-owner' / 'receipts'
        directory.parent.mkdir(mode=0o700)
        directory.mkdir(mode=0o700)
        spawn = Mock()

        def authorize(selection):
            return self.authorize(selection=selection)

        def birth(selection, consume):
            for selected, parent in ((root, (expected[0], expected[1] + 1)),
                                     (root.with_name('different'), expected)):
                with self.subTest(root=selected, parent=parent), self.assertRaisesRegex(
                    store_layout.LayoutFault, 'birth-unproved'
                ):
                    consume(selected, selection.store, PROJECT, parent)
            self.assertFalse(root.exists())
            consume(root, selection.store, PROJECT, expected)
            consume(root, selection.store, PROJECT, expected)

        with (patch.object(store_layout, 'production_root', return_value=root),
              patch.object(self.startup, '_clock_ns', return_value=ISSUED)):
            with self.assertRaisesRegex(store_layout.LayoutFault, 'birth-unproved'):
                self.startup.run_owner(root, PROJECT, initialize=True, project_name='Example',
                                       bridge_port=None, authorize=authorize, launch=spawn,
                                       birth_provider=birth, show=lambda _: None)
        self.assertFalse(root.exists())
        spawn.assert_not_called()

    def test_expiry_after_guarded_birth_retains_exact_receipt(self):
        from relay_engine import store_layout
        for incomplete in (False, True):
            with self.subTest(incomplete=incomplete), tempfile.TemporaryDirectory(dir=self.base) as home:
                home = Path(home)
                root = home / 'store'
                directory = home / '.adt-owner' / 'receipts'
                directory.parent.mkdir(mode=0o700)
                directory.mkdir(mode=0o700)
                now = [ISSUED]
                captured = []
                spawn = Mock()

                def authorize(selection):
                    captured.append(selection)
                    return self.startup.authorize_owner_start(
                        selection, self.owner, prove=self.sign, show=lambda _: None)

                def birth(selection, consume):
                    frame = synthetic_birth(selection, consume, incomplete=incomplete)
                    captured.append(frame)
                    catalogue.reset_mock()
                    ledger.reset_mock()
                    now[0] = EXPIRES
                    return frame

                with (patch.object(store_layout, 'production_root', return_value=root),
                      patch.object(self.startup, '_clock_ns', side_effect=lambda: now[0]),
                      patch.object(store_layout, 'open_catalogue', wraps=store_layout.open_catalogue) as catalogue,
                      patch.object(store_layout, 'open_ledger_runtime', wraps=store_layout.open_ledger_runtime) as ledger):
                    refusal = 'synthetic-birth-unsettled' if incomplete else 'startup_expired'
                    with self.assertRaisesRegex((self.startup.StartupRefused, store_layout.LayoutFault), refusal):
                        self.startup.run_owner(root, PROJECT, initialize=True, project_name='Example',
                                               bridge_port=None, authorize=authorize, launch=spawn,
                                               birth_provider=birth, show=lambda _: None)
                    spawn.assert_not_called()
                    catalogue.assert_not_called()
                    ledger.assert_not_called()
                    with store_layout.IncumbentGuard.acquire(root) as guard:
                        self.assertEqual(guard.read().phase, 'armed' if incomplete else 'idle')
                    if incomplete:
                        self.assertEqual(list(directory.iterdir()), [])
                    else:
                        selection = self.startup.StartSelection.checked(root, captured[0].store, PROJECT)
                        self.assertEqual(self.startup.read_owner_receipt(selection), captured[1])


class IsolatedBridgeStartTests(unittest.TestCase):
    """isolated-start.py --bridge-port: a test store whose serve child serves the operator page."""

    PROGRESS_S = 30
    ADMISSION_S = 20

    def fixture(self, area):
        """A committed candidate checkout of the shipped tools, and a caller with its own HOME and XDG base."""
        from relay_engine import version

        original = Path(__file__).resolve().parents[2]
        candidate, workspace, home, xdg = (area / name for name in ('c', 'w', 'h', 'x'))
        for folder in (workspace, home, xdg):
            folder.mkdir(mode=0o700)
        tools = candidate / 'tools'
        adapters = sorted(path.relative_to(original).as_posix()
                          for path in (original / 'adapters').glob('*.py'))
        for filename in (*version.ROSTER, *adapters, 'isolated-start.py'):
            destination = tools / filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes((original / filename).read_bytes())
        env = {name: value for name, value in os.environ.items()
               if not name.startswith(('GIT_', 'PYTHON', 'ADT_'))}
        env.update(HOME=str(home), TMPDIR=str(area), XDG_RUNTIME_DIR=str(xdg))

        def git(*args):
            return subprocess.check_output(['git', '-C', str(candidate), *args], env=env, timeout=10)

        git('init', '-q')
        git('add', '-f', '--', 'tools')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
            '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'fixture')
        return SimpleNamespace(area=area, candidate=candidate, tools=tools, workspace=workspace, home=home,
                               xdg=xdg, env=env, git=git, head=git('rev-parse', 'HEAD').decode().strip(),
                               python=str(Path(sys.executable).absolute()))

    @staticmethod
    def bytecode(tools):
        return sorted(path.relative_to(tools).as_posix() for path in tools.rglob('*')
                      if path.name == '__pycache__' or path.suffix == '.pyc')

    @contextmanager
    def serving(self, fixture, *extra):
        """Start isolated-start.py as a caller would; stop its serve child with SIGTERM on exit."""
        argv = [fixture.python, '-s', '-E', '-B', str(fixture.tools / 'isolated-start.py'),
                '--candidate', str(fixture.candidate), '--head', fixture.head, '--interpreter', fixture.python,
                '--workspace', str(fixture.workspace), '--root', str(fixture.workspace / 'root'),
                '--seal-root', str(fixture.workspace / 'seal'), '--project', PROJECT,
                '--initialize', '--project-name', 'sender', *extra]
        outcome = {}
        with subprocess.Popen(argv, cwd=fixture.area, env=fixture.env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as parent:
            child, signalled = None, False
            try:
                self.assertTrue(select.select([parent.stdout], [], [], self.PROGRESS_S)[0],
                                'the isolated child did not publish readiness')
                line = parent.stdout.readline()
                if not line:
                    self.fail(parent.stderr.read().decode(errors='replace'))
                ready_path = Path(os.fsdecode(line.strip()))
                ready = json.loads(ready_path.read_bytes())
                child = ready['pid']
                yield ready_path, ready, outcome
                os.kill(child, signal.SIGTERM)
                signalled = True
            finally:
                # The serve child runs in its own session: stop it by its pid when known, else through the parent,
                # which forwards SIGTERM. A SIGKILL to the parent alone would leave the child running.
                if not signalled:
                    if child is not None:
                        self.signal(child, signal.SIGTERM)
                    elif parent.poll() is None:
                        parent.terminate()
                try:
                    stdout, stderr = parent.communicate(timeout=12)
                except subprocess.TimeoutExpired:
                    if child is not None:
                        self.signal(child, signal.SIGKILL)
                    parent.terminate()
                    try:
                        parent.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        parent.kill()
                        parent.communicate(timeout=5)
                    raise
                outcome.update(returncode=parent.returncode, stdout=stdout, stderr=stderr)

    @staticmethod
    def signal(pid, number):
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass

    @staticmethod
    def page(origin, path, *, payload=None, headers=None):
        from http.client import HTTPConnection
        from urllib.parse import urlsplit
        from relay_engine import jcs

        # One attempt per call; a write through the page may be slow on a loaded host.
        connection = HTTPConnection(urlsplit(origin).netloc, timeout=15)
        try:
            connection.request('GET' if payload is None else 'POST', path,
                               None if payload is None else jcs.jcs_encode(payload), headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def admitted(self, origin):
        """GET the launch path; the bridge closes connections unanswered until it admits requests."""
        deadline = time.monotonic() + self.ADMISSION_S
        while True:
            try:
                return self.page(origin, '/')
            except (ConnectionResetError, BrokenPipeError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def until(self, read, what, describe=lambda: None, seconds=None):
        seconds = self.PROGRESS_S if seconds is None else seconds
        deadline = time.monotonic() + seconds
        while True:
            value = read()
            if value:
                return value
            if time.monotonic() >= deadline:
                self.fail(f'{what} did not happen in {seconds} s; {describe()}')
            time.sleep(0.1)

    @staticmethod
    def sweep_tick_s():
        """The xproject sweep's period: nothing wakes it on a submit, so a held transfer waits for its tick."""
        from relay_engine import api_xproject

        [spec] = api_xproject._build_sweep_row(SimpleNamespace(store=None)).specs
        return spec.tick_s

    @staticmethod
    def held(root, relay_id):
        from contextlib import closing
        from relay_engine import held_relays, store_layout

        with closing(store_layout.open_ledger_readonly(root, PROJECT)) as ledger:
            return held_relays.status(ledger, relay_id)

    @staticmethod
    def rings(root, item_id):
        """The notifier's rows for one item: whether a ring was attempted, and how it ended."""
        from contextlib import closing
        from relay_engine import store_layout

        with closing(store_layout.open_catalogue_readonly(root)) as catalogue:
            return [dict(zip(('revision', 'state', 'attempts', 'last_error_class'), row, strict=True)) for row in
                    catalogue.execute('SELECT revision,state,attempts,last_error_class FROM queue_notifications '
                                      'WHERE item_id=? ORDER BY revision', (item_id,)).fetchall()]

    @staticmethod
    def records(stderr):
        return [json.loads(line) for line in stderr.splitlines() if line.startswith(b'{')]

    def test_isolated_start_with_bridge_port(self):
        from urllib.parse import urlsplit

        with tempfile.TemporaryDirectory(prefix='ibs-', dir='/tmp') as scratch:
            fixture = self.fixture(Path(scratch).resolve())
            status_before = fixture.git('status', '--porcelain', '--untracked-files=all')
            bytecode_before = self.bytecode(fixture.tools)
            with self.serving(fixture, '--bridge-port', '0') as (ready_path, ready, outcome):
                self.assertTrue(ready_path.is_relative_to(fixture.workspace / '.adt-runtime'))
                origin = ready.get('bridge_origin')
                self.assertIsNotNone(origin, 'the serve child published no bridge_origin')
                self.assertEqual(urlsplit(origin).hostname, '127.0.0.1')
                status, headers, body = self.admitted(origin)
                self.assertEqual(status, 200, body)
                self.assertTrue(headers['Content-Type'].startswith('text/html'))
                launch_page = ready_path.with_name('open.html')
                self.assertTrue(launch_page.is_file())
                self.assertTrue(launch_page.resolve().is_relative_to(fixture.workspace / '.adt-runtime'))
                self.assertIn(origin.encode() + b'/#launch=', launch_page.read_bytes())
            self.assertEqual(outcome['returncode'], 0, outcome['stderr'].decode(errors='replace'))
            [launch] = [entry['launch_argv'] for entry in self.records(outcome['stderr']) if 'launch_argv' in entry]
            root = fixture.workspace / 'root'
            self.assertEqual(launch, [fixture.python, '-s', '-E', '-B', str(fixture.tools / 'adt'),
                                      'engine', 'serve', '--store-root', str(root),
                                      '--seal-root', str(fixture.workspace / 'seal'), '--bridge-port', '0'])
            # The caller's runtime bases gain nothing; the child's base is inside the workspace.
            self.assertEqual(list(fixture.home.iterdir()), [])
            self.assertEqual(list(fixture.xdg.iterdir()), [])
            # Git status cannot see ignored bytecode, so the listing is the check; Git status is the second one.
            self.assertEqual(self.bytecode(fixture.tools), bytecode_before)
            self.assertEqual(fixture.git('status', '--porcelain', '--untracked-files=all'), status_before)
            notifier = [line.decode(errors='replace') for line in outcome['stderr'].splitlines()
                        if b'notifier' in line]
            print(json.dumps({'isolated_bridge_witness': {
                'bridge_origin_host': urlsplit(origin).hostname, 'launch_status': status,
                'bytecode': bytecode_before, 'notifier_lines': notifier,
                'parent_exit': outcome['returncode']}}, sort_keys=True), flush=True)

    def test_isolated_bridge_page_answers(self):
        import re
        from relay_engine.tests.test_submit import draft

        with tempfile.TemporaryDirectory(prefix='ibp-', dir='/tmp') as scratch:
            fixture = self.fixture(Path(scratch).resolve())
            with self.serving(fixture, '--bridge-port', '0') as (ready_path, ready, outcome):
                origin = ready['bridge_origin']
                self.assertEqual(self.admitted(origin)[0], 200)

                def adt(*args):
                    done = subprocess.run([fixture.python, '-B', str(fixture.tools / 'adt'), *args],
                                          cwd=fixture.area, env=fixture.env, capture_output=True, text=True,
                                          timeout=self.PROGRESS_S)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    return done.stdout

                # The item is made through the engine's own seat commands: two projects, a seat in each,
                # and a transfer from the sender to the receiver with no standing allow.
                ready_arg = ('--ready', str(ready_path))
                sender, key = adt('seat', 'claim', 'planner', '--project', 'sender', '--team', 'local',
                                  *ready_arg).split()
                receiver, _ = adt('seat', 'claim', 'planner', '--project', 'receiver', '--team', 'remote',
                                  *ready_arg).split()
                session = json.loads(adt('sign-in', '--host', 'codex', '--host-session-id', 'bridge-sender',
                                         '--operation-key', 'bridge-sign-in', '--key', key, *ready_arg))
                transfer = fixture.area / 'transfer.md'
                transfer.write_bytes(draft(to=receiver, subject='Bridge transfer'))
                relay = json.loads(adt('submit', str(transfer), '--submission-key', 'bridge-transfer',
                                       '--session-id', session['session_id'], '--key', key, *ready_arg))

                # The credential, with no operator present: the launch secret in the workspace's open.html.
                launch_page = ready_path.with_name('open.html')
                self.assertTrue(launch_page.resolve().is_relative_to(fixture.workspace / '.adt-runtime'))
                launch = re.fullmatch(rb'.*#launch=([A-Za-z0-9_-]{43})".*', launch_page.read_bytes(), re.S)
                self.assertIsNotNone(launch, 'open.html holds no launch secret')
                plain = {'Origin': origin, 'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json'}
                status, session_headers, body = self.page(origin, '/api/session',
                                                          payload={'launch': launch[1].decode()}, headers=plain)
                self.assertEqual(status, 200, body)
                signed = {**plain, 'Cookie': session_headers['Set-Cookie'].split(';', 1)[0],
                          'X-ADT-CSRF': json.loads(body)['csrf_token']}

                def read(path):
                    status, _, body = self.page(origin, '/api/read/' + path, headers=signed)
                    self.assertEqual(status, 200, body)
                    return json.loads(body)['result']

                def post(operation, payload, headers=signed):
                    status, _, body = self.page(origin, '/api/op/' + operation, payload=payload, headers=headers)
                    return status, json.loads(body) if body else None

                def view(item_id):
                    return read(f'queue.get?item_id={item_id}&history_page_size=100')['item']

                item = self.until(lambda: read('queue.list?scope=machine&state=pending'
                                               '&kind=cross_project_permission&page_size=100')['items'],
                                  'the cross_project_permission item',
                                  lambda: (read('queue.list?scope=machine&page_size=100'), relay,
                                           self.held(fixture.workspace / 'root', relay['relay_id'])),
                                  seconds=self.sweep_tick_s() + self.PROGRESS_S)[0]
                answer = {'item_id': item['item_id'], 'expected_revision': item['revision'],
                          'operation_key': 'bridge-allow', 'answer': {'choice': 'allow_always'}}

                # Control: the same answer with no session cookie is refused and the item stays open.
                status, _ = post('queue.answer', answer,
                                 headers={name: value for name, value in signed.items() if name != 'Cookie'})
                self.assertEqual(status, 403)
                self.assertEqual(view(item['item_id'])['state'], 'pending')

                status, reply = post('queue.answer', answer)
                self.assertEqual(status, 200, reply)
                answered = self.until(lambda: (lambda v: v if v['state'] == 'resolved' else None)(
                    view(item['item_id'])), 'the answered item')
                self.assertIn('allow_always', json.dumps(answered['answer']))
                status, allows = post('queue.allows', {})
                self.assertEqual(status, 200, allows)
                [allow] = allows['result']['rows']

                status, revoked = post('queue.revoke', {
                    'sender_project_id': allow['sender_project_id'],
                    'receiver_project_id': allow['receiver_project_id'],
                    'expected_allow_revision': allow['revision'], 'expected_restore_job': allow['restore_job'],
                    'apply_key': 'bridge-revoke'})
                self.assertEqual(status, 200, revoked)
                self.assertEqual(revoked['result'], {'kind': 'applied'})
                status, after = post('queue.allows', {})
                self.assertEqual(status, 200, after)
                self.assertEqual(after['result']['rows'], [])

                # The answer queues a ring for the item's new revision. A stop while a ring is in flight is a
                # provisional stop by design (notifier custody unresolved), so stop only once the notifier is
                # idle: a row for the current revision, and no row that was never attempted. A failed ring waits
                # at least 30 s before its next try.
                def idle():
                    rows = self.rings(fixture.workspace / 'root', item['item_id'])
                    current = int(view(item['item_id'])['revision'])
                    settled = not any(row['state'] == 'pending' and row['attempts'] == 0 for row in rows)
                    return rows if settled and any(row['revision'] == current for row in rows) else None

                rings = self.until(idle, 'an idle notifier',
                                   lambda: (view(item['item_id']), self.rings(fixture.workspace / 'root',
                                                                               item['item_id'])))
            self.assertEqual(outcome['returncode'], 0, outcome['stderr'].decode(errors='replace'))
            notifier = [line.decode(errors='replace') for line in outcome['stderr'].splitlines()
                        if b'notifier' in line]
            print(json.dumps({'isolated_bridge_page_witness': {
                'sender': sender, 'receiver': receiver, 'item_kind': item['kind'],
                'answered_state': answered['state'], 'revoke': revoked['result'],
                'platform': sys.platform, 'rings': rings, 'notifier_lines': notifier}}, sort_keys=True), flush=True)

    def test_isolated_start_bridge_port_refused(self):
        from relay_engine import owner_start

        repo = Path(__file__).resolve().parents[3]
        runner = runpy.run_path(str(repo / 'tools' / 'isolated-start.py'))
        interpreter = str(Path(sys.executable).absolute())

        def main(workspace, value, **patches):
            argv = ['--candidate', str(repo), '--head', 'a' * 40, '--interpreter', interpreter,
                    '--workspace', str(workspace), '--root', str(workspace / 'isolated'),
                    '--seal-root', str(workspace / 'seal'), '--project', PROJECT,
                    '--initialize', '--project-name', 'Fixture', f'--bridge-port={value}']
            evidence = io.StringIO()
            with (patch.object(owner_start, 'run_isolated', return_value=0) as run,
                  patch.object(owner_start, 'isolated_selection') as selection,
                  patch.object(subprocess, 'check_output',
                               side_effect=['a' * 40 + chr(10), b'']) as git,
                  patch.object(subprocess, 'Popen') as spawn,
                  redirect_stderr(evidence)):
                code = runner['main'](argv)
            return code, evidence.getvalue().splitlines(), run, selection, git, spawn

        for value in ('70000', 'x', '-1', '65536', ' 1', '1.0', ''):
            with self.subTest(value=value), tempfile.TemporaryDirectory(dir='/tmp') as temporary:
                workspace = Path(temporary).resolve()
                code, lines, run, selection, git, spawn = main(workspace, value)
                self.assertEqual(code, 1)
                self.assertEqual(len(lines), 1, lines)
                self.assertEqual(json.loads(lines[0]),
                                 {'reason': '--bridge-port must be an integer from 0 to 65535'})
                for call in (run, selection, git, spawn):
                    call.assert_not_called()
                self.assertEqual(list(workspace.iterdir()), [])
        for value in ('0', '65535'):
            with self.subTest(value=value), tempfile.TemporaryDirectory(dir='/tmp') as temporary:
                code, _, run, selection, _, _ = main(Path(temporary).resolve(), value)
                self.assertEqual(code, 0)
                self.assertEqual(selection.call_args.kwargs['bridge_port'], int(value))
                self.assertEqual(run.call_args.kwargs['bridge_port'], int(value))

        # The isolated selection holds the same range for any other caller.
        with tempfile.TemporaryDirectory() as scratch:
            workspace = Path(scratch).resolve()
            (workspace / '.adt-owner' / 'receipts').mkdir(mode=0o700, parents=True)
            (workspace / '.adt-owner').chmod(0o700)
            root = workspace / 'selected'
            for port in (70000, -1, True, '1', 1.0):
                with self.subTest(port=port), self.assertRaisesRegex(owner_start.StartupRefused,
                                                                     '^startup_selection$'):
                    owner_start.isolated_selection(root, PROJECT, seal_root=workspace / 'seal', initialize=True,
                                                   project_name='Example', bridge_port=port)
            for port in (None, 0, 65535):
                with self.subTest(port=port):
                    selected = owner_start.isolated_selection(root, PROJECT, seal_root=workspace / 'seal',
                                                              initialize=True, project_name='Example',
                                                              bridge_port=port)
                    self.assertEqual(selected.bridge_port, port)


if __name__ == '__main__':
    print(child_main(*sys.argv[1:]))
