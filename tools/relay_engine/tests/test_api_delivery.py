"""Delivery Task 4 through API dispatch and a real project StorePort."""
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Event
import unittest
from unittest.mock import patch

from relay_engine import api_keys, api_wire, delivery_state, store_layout
from relay_engine import api_protocol as protocol
from relay_engine.tests import test_api_submit as admission


class TestDelivery(unittest.TestCase):
    _assign_reviewer_in_setup = False
    seal_for_ledger = admission.SubmitServiceTests.seal_for_ledger
    rows = admission.SubmitServiceTests.rows

    def setUp(self):
        admission.SubmitServiceTests.setUp(self)
        self.delivery = delivery_state.DeliveryState(lambda: next(self.tick), lambda _id: True)
        store = self.context.delivery_store_id
        delivery_state.install_state(store, self.delivery)
        self.addCleanup(delivery_state.remove_state, store)

    def invoke(self, operation, args, *, state=None, connection="doorbell"):
        if state is None:
            state = self.states["implementer"]
        state = replace(state, connection_id=connection)
        return protocol.dispatch_api(
            state, api_wire.ApiRequest(str((state.last_request_id or 0) + 1), operation, args),
            self.runtime, self.registry, self.ports,
        )

    def success(self, outcome):
        self.assertIn("result", outcome.response, outcome.response)
        return outcome.response["result"]

    def admit(self, number):
        data = admission.draft(to="platform.implementer", subject=f"delivery {number}")
        result = admission.SubmitServiceTests.call(self, data, key=f"delivery-{number}")
        return self.success(result)

    def wait(self, **args):
        return self.invoke("delivery.wait", {"instance_id": "doorbell", "timeout_ms": "0"} | args)

    def claim(self, relay, holder):
        return self.invoke("delivery.claim", {
            "relay_id": relay, "holder_id": holder, "holder_kind": "doorbell",
        }, connection=holder)

    def test_wait_returns_bound_page(self):
        receipts = [self.admit(i) for i in range(23)]
        page = self.success(self.wait(limit="20"))
        self.assertEqual([row["relay_id"] for row in page["rows"]],
                         [row["relay_id"] for row in receipts[:20]])
        self.assertEqual((page["more"], page["newest_handle"], page["held"]),
                         ("3", receipts[-1]["handle"], None))
        later = self.admit(23)
        page = self.success(self.wait(after_handle=page["newest_handle"]))
        self.assertEqual([row["relay_id"] for row in page["rows"]], [later["relay_id"]])
        self.assertEqual((page["more"], page["newest_handle"], page["held"]),
                         ("0", later["handle"], "23"))

    def test_wait_excludes_held_rows_before_limit(self):
        receipts = [self.admit(i) for i in range(42)]
        for row in receipts[:20] + receipts[-1:]:
            self.success(self.claim(row["relay_id"], "other"))
        page = self.success(self.wait())
        self.assertEqual([row["relay_id"] for row in page["rows"]],
                         [row["relay_id"] for row in receipts[20:40]])
        self.assertEqual((page["more"], page["newest_handle"]), ("1", receipts[40]["handle"]))

    def test_wait_wakes_on_admission(self):
        self.assertIsNotNone(self.registry.operation("delivery.wait"), "missing delivery.wait")
        condition = self.delivery.condition(admission.P)
        parked = Event()
        real_wait = condition.wait

        def observed_wait(*args, **kwargs):
            parked.set()
            return real_wait(*args, **kwargs)

        with (patch.object(condition, "wait", side_effect=observed_wait),
              patch.object(self.writer, "store_id", side_effect=AssertionError) as read_store_id):
            with ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(self.wait, timeout_ms="5000")
                self.assertTrue(parked.wait(2), "wait never parked on its project")
                receipt = self.admit(0)
                page = self.success(result.result(timeout=1))
            read_store_id.assert_not_called()
        self.assertEqual([row["relay_id"] for row in page["rows"]], [receipt["relay_id"]])

    def test_wait_beat_rules(self):
        receipt = self.admit(0)
        binding = self.states["implementer"].binding
        args = binding.project_id, binding.session_id
        self.delivery.publish_report(*args, 1, "armed", "backlog", "doorbell", next(self.tick))
        self.assertIsNone(self.delivery.heard(*args).last_beat_ms)
        answer = self.success(self.wait())
        self.assertEqual(answer["rows"][0]["relay_id"], receipt["relay_id"])
        beat = self.delivery.heard(*args).last_beat_ms
        self.assertIsNotNone(beat)
        self.assertEqual(self.success(self.wait(instance_id="foreign")), answer)
        self.assertEqual(self.delivery.heard(*args).last_beat_ms, beat)
        self.assertEqual(self.wait(limit="0").response["error"]["cause"]["kind"], "invalid_args")
        self.assertEqual(self.delivery.heard(*args).last_beat_ms, beat)

    def test_wait_beat_rules_first_read_refusals(self):
        binding = self.states["implementer"].binding
        args = binding.project_id, binding.session_id
        self.delivery.publish_report(*args, 1, "armed", "backlog", "doorbell", next(self.tick))
        self.success(self.wait())
        beat = self.delivery.heard(*args).last_beat_ms

        with closing(store_layout.open_ledger(self.root, admission.P)) as conn, conn:
            with closing(conn.execute("SELECT state FROM seats WHERE id='implementer'")) as cursor:
                prior_state, = cursor.fetchone()
            conn.execute("UPDATE seats SET state='stood-down' WHERE id='implementer'").close()
        stood_down = self.wait()
        self.assertEqual(stood_down.response["error"]["cause"]["kind"], "seat_stood_down")
        self.assertEqual(self.delivery.heard(*args).last_beat_ms, beat)
        with closing(store_layout.open_ledger(self.root, admission.P)) as conn, conn:
            conn.execute("UPDATE seats SET state=? WHERE id='implementer'", (prior_state,)).close()

        self.assertEqual(self.writer.request_project_stop(admission.P, "test"), "stopped")
        stopped = self.wait()
        self.assertEqual(stopped.response["error"]["cause"]["kind"], "runtime_not_ready")
        self.assertEqual(self.delivery.heard(*args).last_beat_ms, beat)

    def test_wait_beat_rules_later_refusal_keeps_receipt_beat(self):
        binding = self.states["implementer"].binding
        args = binding.project_id, binding.session_id
        self.delivery.publish_report(*args, 1, "armed", "backlog", "doorbell", next(self.tick))
        parked = Event()
        condition = self.delivery.condition(binding.project_id)
        real_wait = condition.wait

        def entered(*wait_args, **kwargs):
            parked.set()
            return real_wait(*wait_args, **kwargs)

        with patch.object(condition, "wait", side_effect=entered):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.wait, timeout_ms="5000")
                self.assertTrue(parked.wait(2), "wait did not reach its park")
                beat = self.delivery.heard(*args).last_beat_ms
                self.assertIsNotNone(beat)
                admission.SubmitServiceTests.sign_in(self, "implementer", "new-session")
                # Task 6 wires this postcommit wake into sign-in. Use its Task 3
                # producer here without pretending that later Task 6 has landed.
                self.delivery.session_ended(*args)
                result = future.result(timeout=1)
        self.assertEqual(result.response["error"]["cause"]["kind"], "session_replaced")
        self.assertEqual(self.delivery.heard(*args).last_beat_ms, beat)

    def test_wait_beat_rules_recheck_instance_when_publishing(self):
        binding = self.states["implementer"].binding
        args = binding.project_id, binding.session_id
        read = self.writer.read
        for replacement in (None, "new-doorbell"):
            with self.subTest(replacement=replacement):
                self.delivery.publish_report(*args, self.delivery.next_version(),
                                             "armed", "backlog", "doorbell", next(self.tick))

                def read_then_change(project, fn):
                    page = read(project, fn)
                    self.delivery.publish_report(*args, self.delivery.next_version(),
                                                 "off" if replacement is None else "armed",
                                                 None, replacement or "doorbell", next(self.tick))
                    return page

                with patch.object(self.writer, "read", side_effect=read_then_change):
                    self.success(self.wait())
                heard = self.delivery.heard(*args)
                self.assertEqual(heard.current_instance, replacement)
                self.assertIsNone(heard.last_beat_ms)

    def test_wait_beat_rules_receipt_time_does_not_regress(self):
        binding = self.states["implementer"].binding
        args = binding.project_id, binding.session_id
        self.delivery.publish_report(*args, 1, "armed", "backlog", "doorbell", next(self.tick))
        read = self.writer.read
        observed = []

        def read_then_newer_beat(project, fn):
            page = read(project, fn)
            late = next(self.tick)
            self.delivery.beat(*args, "doorbell", late)
            observed.append(late)
            return page

        with patch.object(self.writer, "read", side_effect=read_then_newer_beat):
            self.success(self.wait())
        self.assertEqual(len(observed), 1)
        self.assertEqual(self.delivery.heard(*args).last_beat_ms, observed[0])

    def test_wait_bounds_refused_not_clamped(self):
        for args in ({"timeout_ms": "5001"}, {"limit": "0"}, {"limit": "101"}):
            with self.subTest(args=args):
                self.assertEqual(self.wait(**args).response["error"]["cause"]["kind"], "invalid_args")
        self.admit(0)
        self.assertEqual(len(self.success(self.wait(timeout_ms="5000", limit="100"))["rows"]), 1)

    def test_claim_held_and_retry(self):
        relay = self.admit(0)["relay_id"]
        for _ in range(2):
            self.assertEqual(self.success(self.claim(relay, "doorbell")), {"claimed": "true"})
        other = self.claim(relay, "other")
        self.assertEqual(other.response["error"]["code"], "E_API_CONFLICT")
        self.assertEqual(other.response["error"]["cause"]["kind"], "claim_held")
        self.assertEqual(other.state.binding, self.states["implementer"].binding)

    def test_list_with_and_without_claim(self):
        receipts = [self.admit(i) for i in range(2)]
        binding = self.states["implementer"].binding
        key = (binding.project_id, binding.seat_id, binding.session_id, binding.generation, None)
        holder = {"holder_id": "list-reader", "holder_kind": "list"}
        self.assertEqual(len(self.success(self.invoke("delivery.list", {"claim": "false"}))["rows"]), 2)
        self.assertEqual(self.delivery.excluded(*key), frozenset())
        self.assertEqual(len(self.success(self.invoke("delivery.list", {"claim": "true"} | holder))["rows"]), 2)
        self.assertEqual(self.delivery.excluded(*key), {row["relay_id"] for row in receipts})
        rejected = self.invoke("delivery.list", {"claim": "true"} | holder | {"holder_kind": "doorbell"})
        self.assertEqual(rejected.response["error"]["cause"]["kind"], "invalid_args")

    def test_rows_carry_no_path(self):
        receipt = self.admit(0)
        ledger_id, = self.rows("SELECT id FROM relays")[0]
        for outcome in (self.wait(), self.invoke("delivery.list", {"claim": "false"})):
            row, = self.success(outcome)["rows"]
            self.assertEqual(set(row), {"relay_id", "sender", "subject", "reoffer"})
            self.assertEqual(row["relay_id"], ledger_id)
            self.assertEqual(row["relay_id"], receipt["relay_id"])

    def test_delivery_refusal_causes(self):
        relay = self.admit(0)["relay_id"]

        signed = admission.SubmitServiceTests.sign_in(self, "implementer", "replacement")
        replaced = self.wait()
        self.assertEqual(replaced.response["error"]["cause"]["kind"], "session_replaced")
        self.assertIsNone(replaced.state.binding)

        self.states["implementer"] = signed
        self.assertEqual(self.writer.request_project_stop(admission.P, "test"), "stopped")
        for result in (self.wait(), self.invoke("delivery.list", {"claim": "false"})):
            err = result.response["error"]
            self.assertEqual((err["code"], err["cause"]["kind"]),
                             ("E_API_UNAVAILABLE", "runtime_not_ready"))
        self.assertEqual(self.success(self.claim(relay, "doorbell")), {"claimed": "true"})

    def test_delivery_refuses_closed_team(self):
        with closing(store_layout.open_ledger(self.root, admission.P)) as conn, conn:
            conn.execute("UPDATE seats SET state='stood-down' WHERE id='implementer'").close()
            conn.execute("UPDATE team_instances SET closed_at=? WHERE id='team'",
                         (next(self.tick),)).close()
        closed = self.wait()
        self.assertEqual(closed.response["error"]["cause"]["kind"], "team_closed")
        self.assertIsNone(closed.state.binding)

    def test_delivery_port_scoped_to_binding_project(self):
        foreign = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        with closing(store_layout.open_ledger(self.root, foreign, create=True)) as conn, conn:
            conn.execute("INSERT INTO projects(id,name,created_at) VALUES (?, 'foreign', 1)",
                         (foreign,)).close()
            conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                         " VALUES ('team',?,'foreign','pair',1,'operator')", (foreign,)).close()
            for role in ("planner", "implementer"):
                conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                             " VALUES (?,'team',?,'vacant')", (role, role)).close()
            key_id, secret = api_keys.issue_occupant_key(conn, "planner", next(self.tick))
            reader_key, reader_secret = api_keys.issue_occupant_key(conn, "implementer", next(self.tick))
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_layout.reserve_project(conn, foreign, "foreign", 1)
            store_layout.activate_project(conn, foreign)
            store_layout.add_key_route(conn, key_id, foreign, next(self.tick))
            store_layout.add_key_route(conn, reader_key, foreign, next(self.tick))
        self.writer.open_project(foreign)

        def foreign_dispatch(state, operation, args):
            return self.invoke(operation, args, state=state, connection="foreign-sender")

        connected = foreign_dispatch(protocol.initial_connection_state(), "protocol.connect",
                                     {"supported": {"min": "3.0", "max": "3.0"}})
        signed = foreign_dispatch(connected.state, "session.sign-in",
                                  {"key_id": key_id, "key_secret": secret, "host": "codex",
                                   "host_session_id": "foreign", "operation_key": "foreign"})
        self.success(signed)
        self.assertEqual(signed.state.binding.project_id, foreign)

        reader = foreign_dispatch(connected.state, "session.sign-in",
                                  {"key_id": reader_key, "key_secret": reader_secret, "host": "codex",
                                   "host_session_id": "foreign-reader", "operation_key": "foreign-reader"})
        self.success(reader)

        self.assertIsNotNone(self.registry.operation("delivery.wait"), "missing delivery.wait")
        local_project = self.states["implementer"].binding.project_id
        condition = self.delivery.condition(local_project)
        parked = Event()
        real_wait = condition.wait

        def observed_wait(*args, **kwargs):
            parked.set()
            return real_wait(*args, **kwargs)

        with patch.object(condition, "wait", side_effect=observed_wait):
            with patch.object(condition, "notify_all", wraps=condition.notify_all) as notify:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(self.wait, timeout_ms="5000")
                    self.assertTrue(parked.wait(2), "wait did not park in its bound project")
                    other = self.success(foreign_dispatch(signed.state, "relay.submit", {
                        "draft_base64": b64encode(admission.draft(to="foreign.implementer")).decode(),
                        "submission_key": "foreign-one",
                    }))
                    self.assertFalse(pending.done())
                    notify.assert_not_called()
                    receipt = self.admit(0)
                    page = self.success(pending.result(timeout=1))
        self.assertEqual([row["relay_id"] for row in page["rows"]], [receipt["relay_id"]])
        self.assertNotIn(other["relay_id"], [row["relay_id"] for row in page["rows"]])
        foreign_page = self.success(foreign_dispatch(reader.state, "delivery.wait", {
            "instance_id": "foreign-reader", "timeout_ms": "0",
        }))
        self.assertEqual([row["relay_id"] for row in foreign_page["rows"]], [other["relay_id"]])
