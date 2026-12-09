from dataclasses import replace
import unittest

from relay_engine.delivery_state import (
    ACK_KEEP_MS, CLAIM_LEASE_MS, DOORBELL_POLL_INTERVAL_S, NOT_HEARD_AFTER_S,
    Claim, ClaimHeld, ClaimNotHeld, DeliveryState, Heard, heard_state,
)


class TestDeliveryState(unittest.TestCase):
    def setUp(self):
        self.now = 200_000
        self.open = {'conn'}
        self.state = DeliveryState(lambda: self.now, self.open.__contains__)

    def claim(self, **changes):
        return replace(Claim('relay', 'seat', 'session', 2, 'A', 'list', 'conn',
                             self.now, None), **changes)

    def held(self, holder='A', *, session='session', generation=2):
        return self.state.require_holder('p', 'seat', 'relay', session, generation, holder)

    def publish(self, version, state, instance, reason=None):
        return self.state.publish_report('p', 'session', version, state, reason, instance, self.now)

    def test_first_wait_flag_per_instance(self):
        self.assertTrue(self.publish(2, 'armed', 'A'))
        take = self.state.take_first_wait
        self.assertFalse(take('p', 'session', 'B'))
        self.assertTrue(take('p', 'session', 'A'))
        self.assertFalse(take('p', 'session', 'A'))
        self.assertTrue(self.publish(3, 'armed', 'A'))
        self.assertFalse(self.publish(1, 'off', 'A'))
        self.assertFalse(take('p', 'session', 'A'))
        self.assertTrue(self.publish(4, 'off', 'A'))
        self.assertTrue(self.publish(5, 'armed', 'A'))
        self.assertTrue(take('p', 'session', 'A'))
        self.assertFalse(take('p', 'session', 'A'))
        self.assertTrue(self.publish(6, 'armed', 'B'))
        self.assertTrue(self.publish(7, 'armed', 'B'))
        self.assertFalse(self.publish(5, 'off', 'B'))
        self.assertTrue(take('p', 'session', 'B'))
        self.assertFalse(take('p', 'session', 'B'))
        self.state.session_ended('p', 'session')
        self.assertFalse(self.publish(8, 'armed', 'C'))
        self.assertFalse(take('p', 'session', 'C'))

    def test_claim_compare_and_set(self):
        first = self.claim()
        self.state.take('p', first)
        with self.assertRaises(ClaimHeld):
            self.state.take('p', self.claim(holder_id='B'))
        self.assertEqual(self.held(), first)
        self.assertEqual(self.state.excluded('p', 'seat', 'session', 2, 'B'), {'relay'})
        self.assertEqual(self.state.excluded('p', 'seat', 'session', 2, 'A'), set())
        self.assertEqual(self.state.excluded('other', 'seat', 'session', 2, None), set())
        self.state.take('p', first)
        self.assertEqual(self.held(), first)

    def test_list_drain_lease_and_connection_release(self):
        self.assertEqual(CLAIM_LEASE_MS, 30_000)
        for kind in ('list', 'drain', 'doorbell'):
            with self.subTest(kind=kind):
                self.setUp()
                at = self.now
                self.state.take('p', self.claim(holder_kind=kind))
                self.now = at + 29_999
                self.assertEqual(self.held().holder_kind, kind)
                self.now += 1
                if kind == 'doorbell':
                    self.assertEqual(self.held().holder_kind, kind)
                else:
                    with self.assertRaises(ClaimNotHeld):
                        self.held()
                self.now = at + 31_000
                self.state.take('p', self.claim(holder_kind=kind))
                self.open.clear()
                if kind == 'doorbell':
                    self.assertEqual(self.held().holder_kind, kind)
                else:
                    with self.assertRaises(ClaimNotHeld):
                        self.held()

    def test_restored_generation_reuse_releases(self):
        self.state.take('p', self.claim(holder_kind='doorbell'))
        self.assertEqual(self.state.excluded('p', 'seat', 'restored', 2, 'B'), set())
        self.state.take('p', self.claim(holder_id='B', session_id='restored'))
        self.assertEqual(self.held('B', session='restored').session_id, 'restored')

    def test_doorbell_claim_has_no_lease(self):
        self.publish(1, 'armed', 'A')
        self.state.take('p', self.claim(holder_kind='doorbell'))
        self.now += 31_000
        self.open.clear()
        self.assertEqual(self.held().holder_id, 'A')
        self.publish(2, 'armed', 'B')
        with self.assertRaises(ClaimNotHeld):
            self.held()
        self.state.take('p', self.claim(holder_kind='doorbell', holder_id='B'))
        with self.assertRaises(ClaimNotHeld):
            self.held('B', session='next', generation=3)

    def test_acknowledged_claim_kept_then_released(self):
        self.assertEqual(ACK_KEEP_MS, 30_000)
        for kind in ('list', 'drain', 'doorbell'):
            with self.subTest(kind=kind):
                self.setUp()
                self.state.take('p', self.claim(holder_kind=kind))
                at = self.now
                self.state.mark_acknowledged('p', 'seat', 'relay', 'A', at)
                self.now = at + 29_999
                self.assertEqual(self.held().acknowledged_at_ms, at)
                self.now += 1
                with self.assertRaises(ClaimNotHeld):
                    self.held()

    def test_publish_per_instance_versions(self):
        self.assertTrue(self.publish(2, 'armed', 'D'))
        before = self.state.heard('p', 'session')
        self.assertFalse(self.publish(1, 'off', 'D'))
        self.assertEqual(self.state.heard('p', 'session'), before)

    def test_nothing_published_after_session_ended(self):
        self.state.session_ended('p', 'session')
        self.assertFalse(self.publish(1, 'armed', 'D'))
        self.assertEqual(self.state.heard('p', 'session'), Heard(None, None, None, None))

    def test_foreign_non_armed_changes_nothing(self):
        self.assertTrue(self.publish(2, 'armed', 'D', 'backlog'))
        self.state.beat('p', 'session', 'D', self.now + 1)
        before = self.state.heard('p', 'session')
        self.assertTrue(self.publish(3, 'unavailable', 'C', 'monitor-tool'))
        self.assertTrue(self.publish(4, 'off', 'C', 'operator'))
        self.assertEqual(self.state.heard('p', 'session'), before)

    def test_no_fallback_after_clear(self):
        self.publish(2, 'armed', 'B')
        self.state.take('p', self.claim(holder_id='B', holder_kind='doorbell'))
        self.publish(3, 'off', 'B')
        self.publish(1, 'armed', 'A')
        self.state.beat('p', 'session', 'A', self.now)
        self.assertEqual(self.held('B').holder_kind, 'doorbell')
        self.assertEqual(self.state.heard('p', 'session'), Heard(None, None, None, None))

    def test_same_instance_order(self):
        self.assertTrue(self.publish(2, 'off', 'X'))
        self.assertFalse(self.publish(1, 'armed', 'X'))
        self.state.beat('p', 'session', 'X', self.now)
        self.assertEqual(self.state.heard('p', 'session'), Heard(None, None, None, None))

    def test_same_instance_rearm_refreshes_record(self):
        self.publish(1, 'armed', 'D')
        self.now += 10
        self.state.beat('p', 'session', 'D', self.now)
        beat = self.now
        self.now += 10_000
        self.publish(2, 'armed', 'D', 'backlog')
        self.assertEqual(self.state.heard('p', 'session'), Heard('D', self.now, 'backlog', beat))

    def test_clear_empties_record(self):
        self.publish(1, 'armed', 'D')
        self.state.beat('p', 'session', 'D', self.now + 1)
        self.publish(2, 'off', 'D')
        self.state.beat('p', 'session', 'D', self.now + 2)
        self.assertEqual(self.state.heard('p', 'session'), Heard(None, None, None, None))

    def test_beat_only_from_current_doorbell(self):
        self.publish(1, 'armed', 'D')
        self.state.beat('p', 'session', 'D', self.now + 1)
        self.state.beat('p', 'session', 'C', self.now + 2)
        self.assertEqual(self.state.heard('p', 'session').last_beat_ms, self.now + 1)

    def test_heard_state_cases(self):
        self.assertEqual((DOORBELL_POLL_INTERVAL_S, NOT_HEARD_AFTER_S), (5.0, 10.0))
        none = Heard(None, None, None, None)
        first = Heard('D', 2000, 'backlog', None)
        beat = Heard('D', 2000, 'backlog', 3000)
        rows = (
            ((None, None, None), beat, 3000, (None, None, None)),
            (('armed', None, 1000), first, 11999, ('armed', 'backlog', 2000)),
            (('armed', None, 1000), first, 12000, ('off', 'not-heard', 2000)),
            (('armed', None, 1000), beat, 12999, ('armed', 'backlog', 2000)),
            (('armed', None, 1000), beat, 13000, ('off', 'not-heard', 3000)),
            (('armed', None, 1000), none, 1001, ('off', 'not-heard', 1000)),
            (('unavailable', 'monitor-tool', 9999), beat, 12999, ('armed', 'backlog', 2000)),
            (('unavailable', 'monitor-tool', 9999), beat, 13000, ('unavailable', 'monitor-tool', 9999)),
            (('unavailable', 'monitor-tool', 9999), none, 13000, ('unavailable', 'monitor-tool', 9999)),
            (('off', 'operator', 9999), beat, 3001, ('off', 'operator', 9999)),
        )
        for stored, heard, now, expected in rows:
            with self.subTest(stored=stored, heard=heard, now=now):
                self.assertEqual(heard_state(*stored, heard, now), expected)
