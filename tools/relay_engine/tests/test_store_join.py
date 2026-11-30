"""After-restore join prefix, tested independently of row 11."""
from contextlib import closing
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock
from uuid import uuid4

from relay_engine import api_writer, restore_cancel, store_items, store_layout
from relay_engine.tests import records_seal
from relay_engine.tests.test_api_writer import P, ProjectWriterFixture
from relay_engine.tests.test_store_lifecycle import (
    _INCUMBENT_STORE_ID, _incumbent_birth, _incumbent_boot, _materialize_incumbent_store,
)

REPORT = 'report_awaiting_confirmation'


class TestStoreJoin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'store'
        self.cat = store_layout.open_catalogue(self.root, kind='isolated')
        self.addCleanup(self.cat.close)
        self.ledger = store_layout.open_ledger(self.root, P, create=True)
        self.addCleanup(self.ledger.close)
        self.ledger.execute(
            "INSERT INTO projects (id,name,created_at) VALUES (?, 'test', 1)", (P,)).close()
        self.ledger.commit()
        self.port = mock.Mock(spec=api_writer.JoinPort)
        self.port.read.side_effect = lambda fn: fn(self.ledger)
        self.port.read_catalogue.side_effect = lambda fn: fn(self.cat)

    def module(self):
        try:
            from relay_engine import store_join
        except ImportError as error:
            self.fail(f'project_join is missing: {error}')
        return store_join

    def raise_report(self, subject, scope):
        return store_items.write_raise(
            self.cat, kind=REPORT, subject=subject, project_id=scope, fields={}, at_ms=1)

    def hold(self, cause):
        with self.assertRaises(api_writer.ProjectHeld) as error:
            self.module().project_join(self.port, P)
        self.assertEqual((error.exception.project_id, error.exception.kind, error.exception.cause),
                         (P, 'other', cause))

    def test_join_holds_restore_held(self):
        restore_cancel.cancel_all(self.ledger, P, 'job', 1)
        self.hold('restore_held')
        self.port.read_catalogue.assert_not_called()
        records_seal.bind_existing_ledger(self, self.ledger)
        restore_cancel.release(self.ledger, P, 'operator', 2, surface='terminal')
        mod = self.module()
        with mock.patch.object(mod, 'row_11') as tail:
            mod.project_join(self.port, P)
        self.port.read_catalogue.assert_called_once()
        tail.assert_called_once_with(self.port, P)

    def test_join_holds_report_unconfirmed(self):
        first = self.raise_report('store report', None)
        second = self.raise_report('project report', P)
        self.hold(f'report_unconfirmed:{first}')
        store_items.write_end(self.cat, raise_id=first, fields={}, at_ms=2)
        self.hold(f'report_unconfirmed:{second}')
        store_items.write_end(self.cat, raise_id=second, fields={}, at_ms=3)
        mod = self.module()
        with mock.patch.object(mod, 'row_11') as tail:
            mod.project_join(self.port, P)
        tail.assert_called_once_with(self.port, P)

    def test_join_order_and_no_writes(self):
        self.raise_report('report', P)
        restore_cancel.cancel_all(self.ledger, P, 'job', 1)
        changes = self.ledger.total_changes, self.cat.total_changes
        self.hold('restore_held')
        self.port.read_catalogue.assert_not_called()
        self.port.submit.assert_not_called()
        self.assertEqual((self.ledger.total_changes, self.cat.total_changes), changes)


class TestGuardedStoreJoin(ProjectWriterFixture):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'store'
        self.guard, birth = store_layout.IncumbentGuard._create_new(
            self.root, _INCUMBENT_STORE_ID, P)
        self.addCleanup(self.guard.close)
        idle, _ = self.guard.enroll_new(birth)
        owner = store_layout._IncumbentOwner(
            str(uuid4()), os.getpid(), _incumbent_birth(os.getpid()), _incumbent_boot(),
            'fixture-runtime', 'off')
        self.arm = self.guard.arm(idle, owner)
        _materialize_incumbent_store(self.root)

    module = TestStoreJoin.module

    def joined_writer(self, *, hooks=None):
        project_join = self.module().project_join
        self.join_entered = threading.Event()

        def run(port, project):
            self.join_entered.set()
            project_join(port, project)

        join = mock.Mock(side_effect=run)
        writer = api_writer.StoreWriter(self.root, runtime_instance_id='fixture-runtime', hooks=hooks)
        writer.bind_store_arm(self.guard, self.arm, lambda: False,
                              self.guard._admit_members(self.arm))
        self.addCleanup(writer.close)
        writer.start(mode='service', project_join=join)
        self.assertEqual(writer.wait_started().state, 'serving')
        return writer, join

    def outcome(self, writer):
        return writer.join_project(P).wait(time.monotonic() + 3)

    def cancel(self):
        with closing(store_layout.open_ledger(self.root, P)) as ledger:
            restore_cancel.cancel_all(ledger, P, 'job', 1)

    def test_join_without_row_11_never_serves(self):
        mod = self.module()
        hooks = mock.Mock()
        writer, join = self.joined_writer(hooks=hooks)
        self.assertEqual(self.outcome(writer).state, 'not_served')
        join.assert_called_once()
        hooks.ledger_serving.assert_not_called()
        with self.assertRaises(mod.Row11Unbound):
            mod.project_join(mock.Mock(spec=api_writer.JoinPort, **{
                'read.return_value': None, 'read_catalogue.return_value': None}), P)

    def test_restore_held_not_rejoined_by_seal_cleared(self):
        hooks = mock.Mock()
        writer, join = self.joined_writer(hooks=hooks)
        self.cancel()
        self.assertEqual(self.outcome(writer), api_writer.JoinOutcome('held', 'other', 'restore_held'))
        hooks.ledger_opened.assert_not_called()
        join.assert_not_called()
        writer.seal_cleared(P, 'restore_held')
        self.flush(writer)
        hooks.ledger_opened.assert_not_called()
        join.assert_not_called()
        self.assertEqual(self.outcome(writer), api_writer.JoinOutcome('held', 'other', 'restore_held'))
        with mock.patch.object(writer, '_open_guarded',
                               side_effect=store_layout.LayoutFault('member-changed')):
            writer.end_hold(P)
            self.assertNotEqual(self.outcome(writer).cause, 'restore_held')

    def test_end_hold_rejoin_runs_the_join(self):
        writer, join = self.joined_writer()
        self.cancel()
        self.assertEqual(self.outcome(writer), api_writer.JoinOutcome('held', 'other', 'restore_held'))
        join.assert_not_called()
        with closing(store_layout.open_ledger(self.root, P)) as ledger:
            records_seal.bind_existing_ledger(self, ledger)
            restore_cancel.release(ledger, P, 'operator', 2, surface='terminal')
        writer.end_hold(P, rejoin=True)
        self.assertTrue(self.join_entered.wait(3), "release did not start a join")
        join.assert_called_once()
