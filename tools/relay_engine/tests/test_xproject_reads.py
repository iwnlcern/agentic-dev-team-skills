"""Cross-project read contracts, using only isolated writer fixtures."""
import base64
from contextlib import closing
from dataclasses import replace
import sqlite3
import unittest
from unittest import mock
from uuid import UUID

from relay_engine import api_keys, api_protocol, api_sessions, api_submit, api_wire, api_writer
from relay_engine import queries, store_layout, xproject
from relay_engine import api_relay_reads_service as reads
from relay_engine.api_relay_reads_service import RelayReadsService
from relay_engine.tests import test_xproject_admission as admission
from relay_engine.tests.test_api_writer import Job
from relay_engine.tests.test_submit import draft


P, Q = admission.P, admission.Q


def remote_binding(fixture, clock, host_session):
    def provision(conn):
        conn.execute("UPDATE seats SET state='vacant' WHERE id=?", (Q,)).close()
        return api_writer.JobOutcome(True, api_keys.issue_occupant_key(conn, Q, clock()))

    writer = fixture.writer
    key_id, secret = writer.submit(Q, Job(provision, frozenset({writer.ledger_file(Q)}))).value
    with closing(store_layout.open_catalogue(fixture.root)) as catalogue, catalogue:
        store_layout.add_key_route(catalogue, key_id, Q, clock())
    sessions = api_sessions.SessionService(writer, clock)
    result = sessions.run('session.sign-in', dict(
        key_id=key_id, key_secret=secret, host='codex', host_session_id=host_session,
        operation_key=host_session), None)
    fixture.assertIsInstance(result, api_protocol.SessionOutcome)
    return result.binding


class ForeignReadTests(admission._SubmitServiceFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.without_transfer_recovery()

    seed = admission.CrossProjectAdmission.seed
    send = admission.CrossProjectAdmission.send
    durable = admission.CrossProjectAdmission.durable
    admitted = admission.CrossProjectAdmission.admitted
    write = admission.CrossProjectAdmission.write

    def make_relay(self, *, delivered=True):
        self.seed()
        if delivered:
            self.write(lambda conn: conn.execute(
                "INSERT INTO cross_project_allows(receiver_project_id,revision,granted_at,granted_by)"
                " VALUES (?,1,1,'operator')", (Q,)).close())
        return self.admitted(self.send())

    def read(self, relay, *, seat=Q, release=xproject.release, at=20000, meta=False):
        return self.writer.submit_transfer(api_writer.TransferJob(
            P, lambda turn: api_writer.JobOutcome(True, queries.foreign_read(
                turn, relay, queries.ForeignReader(Q, seat), at, release=release, meta=meta)))).value

    def opened(self, relay):
        return self.durable('SELECT opened_at FROM xproject_recipients WHERE relay_id=?', (relay,))

    def test_foreign_read_opens_once(self):
        relay = self.make_relay()
        expected = self.durable('SELECT body FROM bodies WHERE relay_id=?', (relay,))[0][0]
        with_meta = self.read(relay, meta=True)
        self.assertEqual(with_meta.body, expected)
        self.assertEqual(with_meta.unopened, [])
        self.assertIn('digests', with_meta.meta)
        self.assertEqual(with_meta.envelope['to'], [Q])
        self.assertEqual(with_meta.meta['read_state'][0]['opened_at'], 20000)
        self.assertNotIn('parent_project', with_meta.envelope)
        again = self.read(relay, at=21000)
        self.assertEqual(again.body, expected)
        self.assertEqual(again.envelope, with_meta.envelope)
        self.assertIsNone(again.meta)
        self.assertEqual(self.opened(relay), [(20000,)])

    def test_existing_envelope_unchanged(self):
        relay = self.admitted(self.send(to='platform.implementer'))
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            result = queries.read(conn, relay, 'implementer', 20000)
        self.assertEqual(tuple(result.envelope), (
            'handle', 'kind', 'sender', 'to', 'cc', 'subject', 'parent', 'parent_id',
            'verdict', 'needs', 'created_at', 'imported'))
        self.assertEqual(result.envelope['to'], ['implementer'])

    def test_foreign_read_misses_unknown(self):
        relay = self.make_relay(delivered=False)
        for rid, seat in (('not-a-relay', Q), (relay, 'not-the-recipient'), (relay, Q)):
            with self.subTest(rid=rid, seat=seat):
                with self.assertRaises(queries.ForeignReadRefused):
                    self.read(rid, seat=seat, release=lambda *_: self.fail('release called on miss'))
        self.assertEqual(self.opened(relay), [(None,)])
        self.write(lambda conn: conn.execute(
            'INSERT INTO xproject_deliveries VALUES (?,?,?,?)', (relay, Q, '0' * 64, 100)).close())
        with self.assertRaises(queries.ForeignReadRefused):
            self.read(relay, release=lambda *_: self.fail('release called on digest mismatch'))
        self.assertEqual(self.opened(relay), [(None,)])

    def test_delivered_admission_releases(self):
        relay = self.make_relay()
        digest = self.durable('SELECT body_sha256 FROM relays WHERE id=?', (relay,))[0][0]
        calls = []

        def release(conn, target):
            calls.append(target)
            self.assertTrue(xproject.release(conn, target))
            return True

        with self.assertRaises(queries.ForeignReadRefused):
            self.read(relay, release=lambda conn, target: target.recipient_role == 'cc')
        self.assertEqual(self.opened(relay), [(None,)])
        self.read(relay, release=release)
        self.assertEqual(calls, [queries.ForeignReadTarget(relay, digest, P, Q, Q, 'to')])

    def test_foreign_read_release_fault_not_ready(self):
        relay = self.make_relay()
        fault = sqlite3.OperationalError('fixture release fault')

        def broken(_conn, _target):
            raise fault

        with self.assertRaises(sqlite3.Error) as caught:
            self.read(relay, release=broken)
        self.assertIs(caught.exception, fault)
        self.assertEqual(self.opened(relay), [(None,)])

    def test_activity_note_best_effort(self):
        relay = self.make_relay()
        self.read(relay)
        files = frozenset({self.writer.ledger_file(Q)})

        def note(conn):
            queries.note_foreign_activity(conn, Q, 21000)
            raise sqlite3.OperationalError('fixture note failure')

        with self.assertRaisesRegex(sqlite3.OperationalError, 'fixture note failure'):
            self.writer.submit(Q, Job(note, files))
        with closing(store_layout.open_ledger(self.root, Q)) as conn:
            self.assertEqual(conn.execute('SELECT * FROM seat_activity').fetchall(), [])
        self.assertEqual(self.opened(relay), [(20000,)])

        def successful_note(conn):
            queries.note_foreign_activity(conn, Q, 22000)
            return api_writer.JobOutcome(True, None)

        self.assertTrue(self.writer.submit(Q, Job(successful_note, files)).commit)
        with closing(store_layout.open_ledger(self.root, Q)) as conn:
            self.assertEqual(conn.execute('SELECT * FROM seat_activity').fetchall(), [(Q, 22000)])

    def test_foreign_read_guard_keeps_writer_policy(self):
        relay = self.make_relay()
        check = self.make_release_policy_probe(relay)

        for fail in (False, True):
            def run(turn):
                if fail:
                    with self.assertRaises(queries.ForeignReadRefused):
                        queries.foreign_read(turn, relay, queries.ForeignReader(Q, Q), 22000,
                                             release=lambda conn, target: check(conn, target, fail))
                else:
                    queries.foreign_read(turn, relay, queries.ForeignReader(Q, Q), 22000,
                                         release=check)
                self.assertEqual(turn.sender._guards, [])
                self.assertIsNotNone(turn.sender._writer_authorizer)
                return api_writer.JobOutcome(not fail, None)

            outcome = self.writer.submit_transfer(api_writer.TransferJob(P, run))
            self.assertEqual(outcome.commit, not fail)

    def make_release_policy_probe(self, relay):
        def check(conn, target, fail=False):
            self.assertIsInstance(conn, api_writer.TurnConnection)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(len(conn._guards), 1)
            self.assertIsNotNone(conn._writer_authorizer)
            self.assertEqual(target.relay_id, relay)
            if fail:
                raise RuntimeError('fixture semantic refusal')
            return xproject.release(conn, target)
        return check


class ForeignInboxTests(admission._SubmitServiceFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.without_transfer_recovery()

    seed = admission.CrossProjectAdmission.seed
    send = admission.CrossProjectAdmission.send
    durable = admission.CrossProjectAdmission.durable
    admitted = admission.CrossProjectAdmission.admitted
    write = admission.CrossProjectAdmission.write
    def first_relay(self):
        relay = ForeignReadTests.make_relay(self)
        # Admission commits the delivery in P. The catalogue projection is a later job.
        self.catalogue_rows(insert=[relay])
        return relay

    def binding(self):
        return remote_binding(self, lambda: 21000, 'remote')

    def listing(self, binding, *, limit=2, **kwargs):
        return RelayReadsService(self.context).inbox_foreign(dict(limit=str(limit), **kwargs), binding)

    def catalogue_rows(self, *, insert=(), delete=()):
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.executemany('DELETE FROM xproject_inbox WHERE relay_id=?',
                             ((rid,) for rid in delete)).close()
            conn.executemany(
                'INSERT INTO xproject_inbox '
                '(source_project_id, relay_id, receiver_project_id, seat_id, role, delivered_at)'
                ' VALUES (?,?,?,?,?,?)',
                ((P, rid, Q, Q, 'to', 30000) for rid in insert)).close()
            conn.commit()

    def clones(self, relay, count):
        ids = [str(UUID(int=1000000 + i)) for i in range(count)]

        def insert(conn):
            # Keep all source ledger facts in P, but give every copy a new identity.
            conn.executemany(
                'INSERT INTO relays (id,handle,project_id,team_instance_id,bundle_id,kind,verdict,needs,'
                ' subject,sender_seat_id,sender_role,created_at,body_sha256,meta_sha256,body_bytes,'
                ' header_bytes) SELECT ?,?,project_id,team_instance_id,bundle_id,kind,verdict,needs,'
                ' subject,sender_seat_id,sender_role,?,body_sha256,meta_sha256,body_bytes,header_bytes'
                ' FROM relays WHERE id=?',
                ((rid, 100 + i, 101000 + i, relay) for i, rid in enumerate(ids))).close()
            conn.executemany('INSERT INTO bodies SELECT ?,body FROM bodies WHERE relay_id=?',
                             ((rid, relay) for rid in ids)).close()
            conn.executemany(
                'INSERT INTO xproject_transfers SELECT ?,receiver_project_id,body_sha256,state,reason,'
                ' created_at,changed_at,? FROM xproject_transfers WHERE relay_id=?',
                ((rid, 100 + i, relay) for i, rid in enumerate(ids))).close()
            conn.executemany(
                'INSERT INTO xproject_recipients SELECT ?,receiver_project_id,seat_id,address,role,NULL'
                ' FROM xproject_recipients WHERE relay_id=?', ((rid, relay) for rid in ids)).close()
            conn.executemany(
                'INSERT INTO xproject_deliveries SELECT ?,receiver_project_id,body_sha256,30000'
                ' FROM xproject_deliveries WHERE relay_id=?', ((rid, relay) for rid in ids)).close()

        self.write(insert)
        self.catalogue_rows(insert=ids)
        return ids

    def reply_setup(self):
        target = self.first_relay()
        handle = self.durable('SELECT handle FROM relays WHERE id=?', (target,))[0][0]
        binding = self.binding()
        return target, handle, '#' + str(handle) + '@project', binding

    def reply(self, binding, key, **fields):
        payload = draft(to='platform.planner@project', **fields)
        outcome = api_submit.SubmitService(self.context).run({
            'draft_base64': base64.b64encode(payload).decode(), 'submission_key': key,
        }, binding)
        self.assertNotIsInstance(outcome, api_protocol.ComponentRefusal, outcome)
        return outcome['relay_id']

    def allow_reply(self):
        def allow(conn):
            conn.execute(
                "INSERT INTO cross_project_allows(receiver_project_id,revision,granted_at,granted_by)"
                " VALUES (?,1,1,'operator')", (P,)).close()
            return api_writer.JobOutcome(True, None)

        self.assertTrue(self.writer.submit(Q, Job(
            allow, frozenset({self.writer.ledger_file(Q)}))).commit)

    def read_reply_foreign(self, relay):
        return self.writer.submit_transfer(api_writer.TransferJob(
            Q, lambda turn: api_writer.JobOutcome(True, queries.foreign_read(
                turn, relay, queries.ForeignReader(P, 'planner'), 31000,
                release=xproject.release)))).value

    def test_reply_envelope_parent(self):
        target, handle, spelling, binding = self.reply_setup()
        self.allow_reply()
        reply = self.reply(binding, 'parent', parent=spelling)
        with closing(store_layout.open_ledger(self.root, Q)) as conn:
            local = queries.read(conn, reply, Q, 30000)
            candidate = reads.read_candidate(conn, reply, Q)
            self.assertEqual(candidate.result['envelope']['parent_project'], 'project')
        remote = self.read_reply_foreign(reply)
        for result in (local, remote):
            self.assertEqual({key: result.envelope[key]
                              for key in ('parent', 'parent_id', 'parent_project')},
                             dict(parent=handle, parent_id=target, parent_project='project'))

    def test_listing_answered_after_reply(self):
        target, _, spelling, binding = self.reply_setup()
        row, = self.listing(binding)['rows']
        self.assertEqual((row['relay_id'], row['state']), (target, 'unanswered'))
        self.reply(binding, 'listing-reply', parent=spelling)
        row, = self.listing(binding)['rows']
        self.assertEqual((row['relay_id'], row['state']), (target, 'answered'))

    def test_foreign_ref_read_lines(self):
        _, _, spelling, binding = self.reply_setup()
        self.allow_reply()
        earlier = self.reply(binding, 'earlier')
        refs = (earlier, spelling, '#1@receiver')
        reply = self.reply(binding, 'mixed-ref', refs=refs)
        expected = [dict(ordinal=str(i), spelling=value)
                    for i, value in enumerate(refs, 1)]
        remote = self.read_reply_foreign(reply)
        with closing(store_layout.open_ledger(self.root, Q)) as conn:
            local = queries.read(conn, reply, Q, 32000)
            candidate = reads.read_candidate(conn, reply, Q)
            reads.check_candidate(self.registry, candidate)
            self.assertEqual(candidate.result['refs'], expected)
            for result in (local, remote):
                self.assertEqual(result.refs, tuple(queries.RefLine(i, value)
                                                    for i, value in enumerate(refs, 1)))
                wire = reads.project_read(conn, reply, replace(result, envelope=local.envelope))
                self.assertEqual(wire['refs'], expected)
                self.assertEqual(reads.answer_size(wire, 0),
                                 reads.answer_size(candidate.result, candidate.body_bytes))

    def test_foreign_ref_never_answers(self):
        for i, control in enumerate(('parent', 'answers')):
            with self.subTest(control=control):
                if i:
                    self.doCleanups()
                    self.setUp()
                target, _, spelling, binding = self.reply_setup()
                self.reply(binding, 'ref-only', refs=(spelling,))
                self.assertEqual(self.durable('SELECT opened_at FROM xproject_recipients'
                                              ' WHERE relay_id=?', (target,)), [(None,)])
                row, = self.listing(binding)['rows']
                self.assertEqual(row['state'], 'unanswered')
                if control == 'answers':
                    ForeignReadTests.read(self, target)
                self.reply(binding, 'reply-control',
                           **{control: spelling if control == 'parent' else (spelling,)})
                row, = self.listing(binding)['rows']
                self.assertEqual(row['state'], 'answered')

    def test_listing_confirmed_only(self):
        relay = self.first_relay()
        binding = self.binding()
        self.catalogue_rows(insert=['catalogue-only'])
        state = replace(self.states['planner'], binding=binding)
        result = api_protocol.dispatch_api(state, api_wire.ApiRequest(
            str(state.last_request_id + 1), 'relay.inbox-foreign', {'limit': '2'}),
            self.runtime, self.registry, self.ports).response
        self.assertIn('result', result, result)
        rows = result['result']['rows']
        self.assertEqual([row['relay_id'] for row in rows], [relay])
        self.assertEqual(rows[0]['source_project'], 'project')
        self.assertEqual(rows[0]['sender'], 'platform.planner@project')
        self.assertEqual(rows[0]['state'], 'unanswered')
        self.assertIsNone(result['result']['next_before_seq'])
        self.assertEqual(self.durable('SELECT opened_at FROM xproject_recipients'), [(None,)])

    def test_listing_all_dropped_page_moves_on(self):
        relay = self.first_relay()
        binding = self.binding()
        self.catalogue_rows(insert=['catalogue-only-1', 'catalogue-only-2'])
        page = self.listing(binding)
        self.assertEqual(page['rows'], [])
        self.assertIsNotNone(page['next_before_seq'])
        older = self.listing(binding, before_seq=page['next_before_seq'])
        self.assertEqual([row['relay_id'] for row in older['rows']], [relay])
        self.assertIsNone(older['next_before_seq'])

    def test_listing_large_tie_group(self):
        relay = self.first_relay()
        binding = self.binding()
        self.catalogue_rows(delete=[relay], insert=[relay])
        clones = self.clones(relay, 1000)
        page = self.listing(binding, limit=500, since_ms='30000')
        found = [row['relay_id'] for row in page['rows']]
        self.assertEqual(len(found), 500)
        for size in (500, 1):
            page = self.listing(binding, limit=500, since_ms='30000',
                                before_seq=page['next_before_seq'])
            self.assertEqual(len(page['rows']), size)
            found.extend(row['relay_id'] for row in page['rows'])
        self.assertEqual(found, [*reversed(clones), relay])
        self.assertIsNone(page['next_before_seq'])

    def test_listing_removal_and_insertion(self):
        relay = self.first_relay()
        binding = self.binding()
        second, third, fourth = self.clones(relay, 3)
        page = self.listing(binding)
        self.assertEqual([r['relay_id'] for r in page['rows']], [fourth, third])
        self.catalogue_rows(delete=[second, fourth], insert=[fourth])
        page = self.listing(binding, before_seq=page['next_before_seq'])
        self.assertEqual([r['relay_id'] for r in page['rows']], [relay])
        self.assertIsNone(page['next_before_seq'])
        self.assertEqual(self.listing(binding)['rows'][0]['relay_id'], fourth)

    def test_listing_high_water_deletion(self):
        relay = self.first_relay()
        binding = self.binding()
        newer, newest = self.clones(relay, 2)
        page = self.listing(binding, limit=1)
        self.catalogue_rows(delete=[relay, newer, newest], insert=[relay])
        self.assertEqual(self.listing(binding, before_seq=page['next_before_seq'])['rows'], [])
        self.assertEqual([r['relay_id'] for r in self.listing(binding)['rows']], [relay])

    def test_listing_range_invalid_args(self):
        self.first_relay()
        binding = self.binding()
        with mock.patch.object(self.writer, 'read_declared') as read:
            for kwargs in ({'before_seq': '0'}, {'before_seq': str(2**63)},
                           {'since_ms': str(2**48)}):
                with self.subTest(kwargs=kwargs):
                    self.assertEqual(self.listing(binding, **kwargs),
                                     api_protocol.ComponentRefusal('E_API_PROTOCOL', 'invalid_args'))
            read.assert_not_called()

    def test_listing_stale_session(self):
        self.first_relay()
        binding = self.binding()
        with mock.patch.object(self.writer, 'read_declared',
                               wraps=self.writer.read_declared) as read:
            self.assertEqual(self.listing(replace(binding, generation=binding.generation + 1)),
                             api_protocol.ComponentRefusal('E_API_AUTH', 'session_not_current'))
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_args.args[0].ledgers, {Q: 'read'})

    def test_relay_inbox_unchanged(self):
        relay = self.admitted(self.send(to='platform.implementer'))
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.execute("INSERT OR IGNORE INTO project_routes(project_id,name,state,created_at)"
                         " VALUES (?,'project','active',1)", (P,)).close()
            conn.commit()
        result = RelayReadsService(self.context).inbox({
            'limit': '1', 'seat_address': 'platform.implementer@project'})
        self.assertEqual(result['rows'][0]['relay_id'], relay)
        self.assertEqual(tuple(result['rows'][0]), (
            'relay_id', 'handle', 'created_at', 'sender', 'subject', 'subject_over_bound', 'needs', 'state'))
