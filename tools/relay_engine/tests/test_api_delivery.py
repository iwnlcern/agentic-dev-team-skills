"""Delivery Task 4 through API dispatch and a real project StorePort."""
import ast
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from itertools import repeat
from pathlib import Path
from threading import Event, local
import unittest
from unittest.mock import patch

from relay_engine import api_keys, api_wire, api_writer, delivery_state, store_layout, store_steps
from relay_engine import api_protocol as protocol
from relay_engine.tests import test_api_submit as admission, test_api_writer as writer_tests


ENDING_STEPS = frozenset({"end_session_step", "record_session_step"})
ENDING_ACTS = {("tools/relay_engine/api_sessions.py", "SessionService._run_job"):
               "SessionService.run"}


class _CallsByFunction(ast.NodeVisitor):
    def __init__(self):
        self.scope = []
        self.calls = {}

    def _visit_definition(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = _visit_definition

    def visit_Call(self, node):
        self.calls.setdefault(".".join(self.scope), []).append(node.func)
        self.generic_visit(node)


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

    def is_open(self, *, project=None, session=None, generation=None, state=None):
        binding = self.states["implementer"].binding
        return self.invoke("session.is-open", {
            "project_id": admission.P if project is None else project,
            "session_id": binding.session_id if session is None else session,
            "generation": str(binding.generation if generation is None else generation),
        }, state=state)

    def test_is_open_answers(self):
        self.assertEqual(self.success(self.is_open()), {"state": "open"})
        self.assertEqual(self.success(self.is_open(generation=999)), {"state": "closed"})
        self.assertEqual(self.success(self.is_open(session="missing")), {"state": "unknown-session"})
        creating = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
            store_layout.reserve_project(catalogue, creating, "creating", 1)
        with (patch.object(self.writer, "read_catalogue", wraps=self.writer.read_catalogue) as route,
              patch.object(self.writer, "read_declared", wraps=self.writer.read_declared) as ledger):
            self.assertEqual(self.success(self.is_open(project="not-canonical")),
                             {"state": "unknown-session"})
            route.assert_not_called()
            self.assertEqual(self.success(self.is_open(project="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")),
                             {"state": "unknown-session"})
            route.assert_called_once()
            self.assertEqual(self.success(self.is_open(project=creating)),
                             {"state": "unknown-session"})
            self.assertEqual(route.call_count, 2)
            ledger.assert_not_called()
        self.success(self.end_current_session())
        self.assertEqual(self.success(self.is_open()), {"state": "closed"})

    def test_is_open_refusing_rows(self):
        from relay_engine import errors

        def unavailable(result):
            self.assertEqual(result.response.get("error", {}).get("code"),
                             "E_API_UNAVAILABLE", result.response)
            self.assertEqual(result.response["error"]["cause"]["kind"], "runtime_not_ready")

        for reason in ("store_held", "closed", "project_not_served", "busy", "rollback_failed"):
            with (self.subTest(reason=reason),
                  patch.object(self.writer, "read_declared",
                               side_effect=api_writer.WriterUnavailable(reason))):
                unavailable(self.is_open())
        for cause in ("missing", "unsafe-file", "wrong-project", "no-project-row", "busy"):
            with (self.subTest(layout=cause),
                  patch.object(self.writer, "read_declared",
                               side_effect=store_layout.LayoutFault(cause))):
                unavailable(self.is_open())
        with patch.object(self.writer, "read_declared",
                          side_effect=errors.error_for("E-SCHEMA-MISMATCH", found="wrong")):
            unavailable(self.is_open())
        with patch.object(self.writer, "read_catalogue",
                          side_effect=api_writer.WriterUnavailable("closed")):
            unavailable(self.is_open())

        with self.subTest(identity="served ledger missing"):
            path = store_layout.ledger_path(self.root, admission.P)
            held = path.with_suffix(".held")
            path.rename(held)
            try:
                unavailable(self.is_open())
            finally:
                held.rename(path)
        with (self.subTest(identity="catalogue binding refused"),
              patch.object(self.writer, "read_catalogue",
                           side_effect=api_writer.UndeclaredFile()),
              patch.object(self.writer, "read_declared") as ledger):
            unavailable(self.is_open())
            ledger.assert_not_called()

    def test_is_open_binds_nothing(self):
        bound = self.states["implementer"]
        unbound = replace(bound, binding=None)
        for state in (bound, unbound):
            for args, expected in (({}, "open"), ({"generation": 999}, "closed"),
                                   ({"project": "none"}, "unknown-session")):
                with self.subTest(bound=state is bound, expected=expected):
                    answer = self.is_open(state=state, **args)
                    self.assertEqual(self.success(answer), {"state": expected})
                    self.assertIs(answer.state.binding, state.binding)

    def test_is_open_writes_nothing(self):
        def snapshot():
            with closing(store_layout.open_ledger_readonly(self.root, admission.P)) as conn:
                with closing(conn.execute(
                        "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")) as cur:
                    tables = cur.fetchall()
                rows = {}
                for (name,) in tables:
                    quoted = '"' + name.replace('"', '""') + '"'
                    with closing(conn.execute("SELECT * FROM " + quoted)) as cur:
                        rows[name] = sorted(cur.fetchall(), key=repr)
                return rows

        before = snapshot()
        with (patch.object(self.writer, "read_declared", wraps=self.writer.read_declared) as ledger,
              patch.object(self.writer, "submit_declared", side_effect=AssertionError)):
            self.assertEqual(self.success(self.is_open()), {"state": "open"})
        ledger.assert_called_once()
        self.assertEqual(ledger.call_args.args[0], store_steps.Declared(None, {admission.P: "read"}))
        self.assertEqual(snapshot(), before)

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

    def end_current_session(self, *, state=None):
        binding = self.states["implementer"].binding
        key_id, key_secret = self.keys["implementer"]
        return self.invoke("session.end", {"key_id": key_id, "key_secret": key_secret,
                                           "session_id": binding.session_id,
                                           "operation_key": "end-current"}, state=state)

    def test_each_ending_act_wakes_held_wait(self):
        condition = self.delivery.condition(admission.P)
        real_wait = condition.wait
        for act, refusal in (("end", "session_not_current"), ("replace", "session_replaced")):
            with self.subTest(act=act):
                parked = Event()
                self.states["implementer"] = admission.SubmitServiceTests.sign_in(
                    self, "implementer", f"before-{act}")

                def observed_wait(*args, **kwargs):
                    parked.set()
                    return real_wait(*args, **kwargs)

                with (patch.object(condition, "wait", side_effect=observed_wait),
                      ThreadPoolExecutor(max_workers=1) as pool):
                    waiting = pool.submit(self.wait, timeout_ms="5000")
                    try:
                        self.assertTrue(parked.wait(2), "delivery.wait never parked")
                        if act == "end":
                            self.success(self.end_current_session())
                        else:
                            admission.SubmitServiceTests.sign_in(self, "implementer", "replacement")
                        answer = waiting.result(timeout=1)
                        self.assertEqual(answer.response["error"]["cause"]["kind"], refusal)
                    finally:
                        self.delivery.relay_admitted(admission.P)

    def test_ending_acts_census(self):
        root = Path(__file__).resolve().parents[3]
        ending = set()
        calls = {}
        for path in (root / "tools/relay_engine").rglob("*.py"):
            parts = path.relative_to(root).parts
            if "tests" in parts or parts == ("tools", "relay_engine", "queries.py"):
                continue
            visitor = _CallsByFunction()
            visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
            for qualified, targets in visitor.calls.items():
                key = (path.relative_to(root).as_posix(), qualified)
                calls[key] = targets
                if any((isinstance(call, ast.Name) and call.id in ENDING_STEPS)
                       or (isinstance(call, ast.Attribute) and call.attr in ENDING_STEPS)
                       for call in targets):
                    ending.add(key)
        self.assertEqual(ending, set(ENDING_ACTS))
        for (path, _), notifier in ENDING_ACTS.items():
            with self.subTest(path=path, notifier=notifier):
                self.assertTrue(any(
                    isinstance(call, ast.Attribute) and call.attr == "notify_session_ended"
                    and isinstance(call.value, ast.Name) and call.value.id == "delivery_state"
                    for call in calls.get((path, notifier), ())), "missing post-commit notifier")

    def test_unconfirmed_end_notifies_nothing(self):
        condition = self.delivery.condition(admission.P)
        real_wait = condition.wait
        parked = Event()

        def observed_wait(*args, **kwargs):
            parked.set()
            return real_wait(*args, **kwargs)

        with (patch.object(condition, "wait", side_effect=observed_wait),
              ThreadPoolExecutor(max_workers=1) as pool):
            waiting = pool.submit(self.wait, timeout_ms="5000")
            try:
                self.assertTrue(parked.wait(2), "delivery.wait never parked")
                with (patch.object(self.writer, "submit",
                                   return_value=api_writer.JobOutcome(False, None, indeterminate=True)),
                      patch.object(condition, "notify_all", wraps=condition.notify_all) as wake):
                    result = self.end_current_session()
                    self.assertEqual(result.response["error"]["cause"]["kind"], "handler_fault")
                    wake.assert_not_called()
                self.assertFalse(waiting.done())
                self.success(self.report("armed"))
                binding = self.states["implementer"].binding
                heard = self.delivery.heard(binding.project_id, binding.session_id)
                self.assertEqual(heard.current_instance, "doorbell")
            finally:
                self.admit(0)
            self.success(waiting.result(timeout=1))

    def test_failed_wake_preserves_committed_end_and_replay(self):
        binding = self.states["implementer"].binding
        seen = []

        def failed_wake(store_id, project_id, session_id):
            self.assertEqual((store_id, project_id, session_id),
                             (self.context.delivery_store_id, binding.project_id, binding.session_id))
            seen.extend(self.rows("SELECT ended_at FROM seat_sessions WHERE id=?", (session_id,)))
            raise RuntimeError("wake failed after commit")

        with (patch.object(delivery_state, "notify_session_ended", side_effect=failed_wake) as wake,
              patch.object(self.writer, "store_id", side_effect=AssertionError) as store_id):
            ended = self.end_current_session()
            result = self.success(ended)
            self.assertEqual(seen, [(int(result["ended_at"]),)])
            replay = self.success(self.end_current_session(state=ended.state))
            self.assertEqual(replay, dict(result, receipt="replayed"))
            wake.assert_called_once()
            store_id.assert_not_called()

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

    def acknowledge(self, relay, holder="doorbell"):
        return self.invoke("delivery.acknowledge", {"relay_id": relay, "holder_id": holder},
                           connection=holder)

    def report(self, state, instance="doorbell", reason=None):
        args = {"state": state, "instance_id": instance}
        if reason is not None:
            args["reason"] = reason
        return self.invoke("session.doorbell-state", args, connection=instance)

    def stored_report(self):
        binding = self.states["implementer"].binding
        row, = self.rows("SELECT doorbell_state, doorbell_reason, doorbell_at"
                         " FROM seat_sessions WHERE id=?", (binding.session_id,))
        return row

    def stored_mark(self, relay):
        binding = self.states["implementer"].binding
        row, = self.rows("SELECT delivered_at, delivered_generation FROM recipients"
                         " WHERE relay_id=? AND seat_id=?", (relay, binding.seat_id))
        return row

    def test_lost_ack_reply_retry(self):
        self.assertIsNotNone(self.registry.operation("delivery.acknowledge"))
        relays = [self.admit(number)["relay_id"] for number in range(3)]
        binding = self.states["implementer"].binding
        submit = self.writer.submit
        for number, (relay, commits) in enumerate(zip(relays[:2], (True, False), strict=True)):
            with self.subTest(commits=commits):
                now = 100_000 + number * 100_000
                self.tick = repeat(now)
                self.success(self.claim(relay, "doorbell"))

                def lose_reply(project, job):
                    if commits:
                        outcome = submit(project, job)
                        self.assertTrue(outcome.commit)
                        return replace(outcome, indeterminate=True)
                    return api_writer.JobOutcome(False, None, indeterminate=True)

                with patch.object(self.writer, "submit", side_effect=lose_reply) as lost:
                    result = self.acknowledge(relay)
                    self.assertEqual(result.response["error"]["cause"]["kind"], "handler_fault")
                    lost.assert_called_once()
                claim = self.delivery.require_holder(
                    binding.project_id, binding.seat_id, relay, binding.session_id,
                    binding.generation, "doorbell")
                self.assertIsNone(claim.acknowledged_at_ms)
                mark = (now, binding.generation)
                self.assertEqual(self.stored_mark(relay), mark if commits else (None, None))
                first_confirmed = now + 1000
                self.tick = repeat(first_confirmed)
                self.assertEqual(self.success(self.acknowledge(relay)),
                                 {"outcome": "repeat" if commits else "first"})
                expected = mark if commits else (first_confirmed, binding.generation)
                self.tick = repeat(first_confirmed + 29_000)
                self.assertEqual(self.success(self.acknowledge(relay)), {"outcome": "repeat"})
                self.assertEqual(self.stored_mark(relay), expected)
                self.tick = repeat(first_confirmed + 30_000)
                result = self.acknowledge(relay)
                self.assertEqual(result.response["error"]["cause"]["kind"], "claim_not_held")
                self.assertEqual(self.stored_mark(relay), expected)
        new_relay = relays[-1]
        self.success(self.claim(new_relay, "doorbell"))
        self.assertEqual(self.success(self.acknowledge(new_relay)), {"outcome": "first"})
        self.delivery.require_holder(binding.project_id, binding.seat_id, new_relay,
                                     binding.session_id, binding.generation, "doorbell")
        restarted = delivery_state.DeliveryState(lambda: next(self.tick), lambda _id: True)
        store = self.writer.store_id()
        delivery_state.remove_state(store)
        delivery_state.install_state(store, restarted)
        result = self.acknowledge(new_relay)
        self.assertEqual(result.response["error"]["cause"]["kind"], "claim_not_held")
        self.assertEqual(self.success(self.wait())["rows"], [])

    def test_job_checks_whole_binding_in_transaction(self):
        for op in ("delivery.acknowledge", "session.doorbell-state"):
            self.assertIsNotNone(self.registry.operation(op))
        for op in ("acknowledge", "report"):
            for cause, sql in (
                ("key_replaced", "UPDATE seat_occupants SET ended_at=90000 WHERE id=?"),
                ("seat_stood_down", "UPDATE seats SET state='stood-down' WHERE id=?"),
            ):
                with self.subTest(op=op, cause=cause):
                    self.check_revoked_while_queued(op, cause, sql)

    def check_revoked_while_queued(self, op, cause, sql):
        binding = self.states["implementer"].binding
        project = binding.project_id
        relay = self.admit(f"{op}-{cause}")["relay_id"]
        self.success(self.report("armed"))
        self.success(self.wait())
        self.success(self.claim(relay, "doorbell"))
        before = self.stored_report(), self.delivery.heard(project, binding.session_id)
        claim_key = (project, binding.seat_id, relay, binding.session_id,
                     binding.generation, "doorbell")
        claim = self.delivery.require_holder(*claim_key)
        parked, release, queued_revoke, queued_delivery = (Event() for _ in range(4))
        caller = local()
        if cause == "key_replaced":
            target = binding.occupant_id
            reset = "UPDATE seat_occupants SET ended_at=? WHERE id=?"
            previous = None
        else:
            target = binding.seat_id
            reset = "UPDATE seats SET state=? WHERE id=?"
            (previous,), = self.rows("SELECT state FROM seats WHERE id=?", (target,))

        class Job:
            files = frozenset({self.writer.ledger_file(project)})

            def __init__(self, run):
                self.run = run

        def block(_conn):
            parked.set()
            if not release.wait(5):
                raise AssertionError("worker blocker was not released")
            return api_writer.JobOutcome(False, None)

        def revoke(conn):
            with closing(conn.execute(sql, (target,))) as cursor:
                self.assertEqual(cursor.rowcount, 1)
            return api_writer.JobOutcome(True, None)

        def restore(conn):
            conn.execute(reset, (previous, target)).close()
            return api_writer.JobOutcome(True, None)

        def call(label, action, *args):
            caller.label = label
            try:
                return action(*args)
            finally:
                del caller.label

        def phase(name):
            event = getattr(caller, "label", None)
            if name == "queued" and event is not None:
                event.set()

        action = (lambda: self.acknowledge(relay)) if op == "acknowledge" else (
            lambda: self.report("armed", "other"))
        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                blocker = pool.submit(self.writer.submit, project, Job(block))
                try:
                    self.assertTrue(parked.wait(2))
                    self.phase = phase
                    revoked = pool.submit(call, queued_revoke, self.writer.submit, project, Job(revoke))
                    self.assertTrue(queued_revoke.wait(2), "revocation was not queued")
                    delivery = pool.submit(call, queued_delivery, action)
                    self.assertTrue(queued_delivery.wait(2), "delivery job was not queued")
                finally:
                    release.set()
                blocker.result(timeout=3)
                self.assertTrue(revoked.result(timeout=3).commit)
                rejected = delivery.result(timeout=3)
            self.assertEqual(self.stored_mark(relay), (None, None))
            self.assertEqual((self.stored_report(),
                              self.delivery.heard(project, binding.session_id)), before)
            self.assertEqual(self.delivery.require_holder(*claim_key), claim)
            self.assertEqual(rejected.response["error"]["cause"]["kind"], cause)
            self.assertIsNone(rejected.state.binding)
        finally:
            self.phase = None
            self.assertTrue(self.writer.submit(project, Job(restore)).commit)

    def test_reports_publish_in_commit_order(self):
        self.assertIsNotNone(self.registry.operation("session.doorbell-state"))
        binding = self.states["implementer"].binding
        key = (binding.project_id, binding.session_id)
        for number, delta in enumerate((0, -1)):
            with self.subTest(clock_delta=delta):
                self.tick = iter(range(10_000 + number * 10_000, 20_000 + number * 10_000))
                relay = self.admit(f"version-{number}")["relay_id"]
                a, b = f"a-{number}", f"b-{number}"
                self.success(self.report("armed", a))
                self.success(self.claim(relay, a))
                committed, resume = Event(), Event()
                publish = self.delivery.publish_report
                versions = {}

                def pause(project_id, session_id, version, state, reason, instance_id, at_ms):
                    versions[instance_id] = version
                    if instance_id == a:
                        committed.set()
                        self.assertTrue(resume.wait(3), "first report was not released")
                    return publish(project_id, session_id, version, state, reason, instance_id, at_ms)

                now = 200_000 + number * 100_000
                self.tick = repeat(now)
                with patch.object(self.delivery, "publish_report", side_effect=pause):
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        older = pool.submit(self.report, "armed", a, "backlog")
                        try:
                            self.assertTrue(committed.wait(2))
                            self.assertEqual(self.stored_report(), ("armed", "backlog", now))
                            self.tick = repeat(now + delta)
                            self.success(self.report("armed", b))
                        finally:
                            resume.set()
                        self.success(older.result(timeout=2))
                self.assertLess(versions[a], versions[b])
                self.assertEqual(self.stored_report(), ("armed", None, now + delta))
                self.assertEqual(self.delivery.heard(*key).current_instance, b)
                self.assertEqual(self.delivery.excluded(
                    binding.project_id, binding.seat_id, binding.session_id,
                    binding.generation, None), frozenset())

    def test_doorbell_claim_across_stop(self):
        for op in ("delivery.acknowledge", "session.doorbell-state"):
            self.assertIsNotNone(self.registry.operation(op))
        relays = [self.admit(number)["relay_id"] for number in range(2)]
        binding = self.states["implementer"].binding
        project = binding.project_id
        self.tick = repeat(100_000)
        self.success(self.report("armed"))
        for relay in relays:
            self.success(self.claim(relay, "doorbell"))
        self.assertEqual(self.writer.request_project_stop(project, "test"), "stopped")
        # Drain the queued close before requesting a start, which changes admission state.
        barrier = api_writer.DeclaredJob(
            store_steps.Declared("written", {}), lambda _conns: api_writer.JobOutcome(False, None))
        self.writer.submit_declared(barrier)
        self.assertNotIn(project, self.writer.served_projects())
        stopped = self.acknowledge(relays[0])
        self.assertEqual(stopped.response["error"]["cause"]["kind"], "runtime_not_ready")
        self.assertEqual(stopped.state.binding, binding)
        self.assertEqual(self.stored_mark(relays[0]), (None, None))
        self.assertEqual(self.writer.request_project_start(project, "test"), "started")
        self.writer.open_project(project)
        self.assertIn(project, self.writer.served_projects())
        self.tick = repeat(130_001)

        def list_claim(relay):
            return self.invoke("delivery.claim", {
                "relay_id": relay, "holder_id": "list", "holder_kind": "list",
            }, connection="list")

        for relay in relays:
            refused = list_claim(relay)
            self.assertIn("error", refused.response, "list claim displaced a live doorbell claim")
            self.assertEqual(refused.response["error"]["cause"]["kind"], "claim_held")
        self.assertEqual(self.success(self.acknowledge(relays[0])), {"outcome": "first"})
        mark = (130_001, binding.generation)
        self.assertEqual(self.stored_mark(relays[0]), mark)
        self.tick = repeat(130_002)
        self.assertEqual(self.success(self.acknowledge(relays[0])), {"outcome": "repeat"})
        self.assertEqual(self.stored_mark(relays[0]), mark)
        self.success(self.report("armed", "replacement"))
        self.assertEqual(self.success(list_claim(relays[1])), {"claimed": "true"})
        self.assertEqual(self.stored_mark(relays[1]), (None, None))

    def test_ack_words_and_marks(self):
        relay = self.admit(0)["relay_id"]
        seat = self.states["implementer"].binding

        def mark(relay_id):
            row, = self.rows("SELECT delivered_at, delivered_generation FROM recipients"
                             " WHERE relay_id=? AND seat_id=?", (relay_id, seat.seat_id))
            return row

        self.success(self.claim(relay, "doorbell"))
        rejected = self.acknowledge(relay, "other")
        self.assertEqual(rejected.response["error"]["cause"]["kind"], "claim_not_held")
        self.assertEqual(mark(relay), (None, None))
        self.assertEqual(self.success(self.acknowledge(relay)), {"outcome": "first"})
        delivered_at, generation = mark(relay)
        self.assertIsNotNone(delivered_at)
        self.assertEqual(generation, seat.generation)

        cc = admission.draft(to="platform.reviewer", cc="platform.implementer")
        cc_relay = self.success(admission.SubmitServiceTests.call(self, cc, key="cc-only"))["relay_id"]
        self.success(self.claim(cc_relay, "doorbell"))
        rejected = self.acknowledge(cc_relay)
        self.assertEqual(rejected.response["error"]["cause"]["kind"], "not_a_recipient")
        self.assertEqual(mark(cc_relay), (None, None))
        self.assertEqual(mark(relay), (delivered_at, generation))

    def test_late_report_refused(self):
        binding = self.states["implementer"].binding
        before = self.stored_report()
        with closing(store_layout.open_ledger(self.root, admission.P)) as conn, conn:
            conn.execute("UPDATE seat_sessions SET ended_at=? WHERE id=?",
                         (next(self.tick), binding.session_id)).close()
        rejected = self.report("armed")
        self.assertEqual(rejected.response["error"]["cause"]["kind"], "session_not_current")
        self.assertIsNone(rejected.state.binding)
        self.assertEqual(self.stored_report(), before)

    def test_report_pairs_refused_before_job(self):
        before = self.stored_report()
        with patch.object(self.writer, "submit", wraps=self.writer.submit) as submit:
            for state, reason in (("armed", "monitor-tool"), ("off", None)):
                with self.subTest(state=state, reason=reason):
                    rejected = self.report(state, reason=reason)
                    self.assertEqual(rejected.response["error"]["cause"]["kind"], "invalid_args")
            submit.assert_not_called()
        self.assertEqual(self.stored_report(), before)

    def test_monitor_tool_report_sets_no_current(self):
        binding = self.states["implementer"].binding
        key = (binding.project_id, binding.session_id)
        result = self.success(self.report("unavailable", "foreign", "monitor-tool"))
        self.assertEqual(self.stored_report(), ("unavailable", "monitor-tool", int(result["doorbell_at"])))
        self.assertIsNone(self.delivery.heard(*key).current_instance)
        self.success(self.report("armed"))
        before = self.delivery.heard(*key)
        self.assertEqual(before.current_instance, "doorbell")
        result = self.success(self.report("unavailable", "foreign", "monitor-tool"))
        self.assertEqual(self.stored_report(), ("unavailable", "monitor-tool", int(result["doorbell_at"])))
        self.assertEqual(self.delivery.heard(*key), before)

    def test_delayed_armed_survives_foreign_report(self):
        self.assertIsNotNone(self.registry.operation("session.doorbell-state"),
                             "missing session.doorbell-state")
        binding = self.states["implementer"].binding
        key = (binding.project_id, binding.session_id)
        committed, resume = Event(), Event()
        publish = self.delivery.publish_report

        def pause(project_id, session_id, version, state, reason, instance_id, at_ms):
            if instance_id == "doorbell":
                committed.set()
                self.assertTrue(resume.wait(3), "delayed publication never released")
            return publish(project_id, session_id, version, state, reason, instance_id, at_ms)

        with patch.object(self.delivery, "publish_report", side_effect=pause):
            with ThreadPoolExecutor(max_workers=1) as pool:
                armed = pool.submit(self.report, "armed")
                try:
                    self.assertTrue(committed.wait(2), "armed report did not reach postcommit publication")
                    self.assertEqual(self.stored_report()[0], "armed")
                    self.success(self.report("unavailable", "foreign", "monitor-tool"))
                    self.assertIsNone(self.delivery.heard(*key).current_instance)
                finally:
                    resume.set()
                result = self.success(armed.result(timeout=2))
        heard = self.delivery.heard(*key)
        self.assertEqual(heard.current_instance, "doorbell")
        self.assertEqual(heard.armed_at_ms, int(result["doorbell_at"]))
        self.assertIsNone(heard.last_beat_ms)
        self.success(self.wait())
        self.assertIsNotNone(self.delivery.heard(*key).last_beat_ms)


class TestStoppedSessionRead(writer_tests.GuardedWriterFixture):
    def setUp(self):
        super().setUp()
        from relay_engine import api_platform, api_schema, api_submit

        self.project = writer_tests.P
        with closing(store_layout.open_ledger(self.root, self.project)) as conn, conn:
            conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                         " VALUES ('team',?,'platform','pair',1,'operator')", (self.project,)).close()
            conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                         " VALUES ('seat','team','implementer','vacant')").close()
            api_keys.issue_occupant_key(conn, "seat", 2)
            from relay_engine.queries import record_session_step
            self.session = record_session_step(conn, "host-session", "codex", "seat", 3)

        build = api_platform.build_platform()
        self.registry = build.registry
        ctx = api_submit.ServiceContext(self.writer, lambda: 4, str(self.root))
        self.ports = {op: build.composition.port_factories[owner](ctx)
                      for op, owner in build.composition.owners.items()}
        artifact = api_schema.export_schema(self.registry, "3.0")
        self.runtime = protocol.RuntimeContext("scratch-store", "isolated", "test", "3.0.0",
                                               "a" * 64, True, {"3.0": artifact})
        connected = protocol.dispatch_api(protocol.initial_connection_state(),
            api_wire.ApiRequest("1", "protocol.connect", {"supported": {"min": "3.0", "max": "3.0"}}),
            self.runtime, self.registry, self.ports)
        self.connected = connected.state
        self.assertEqual(self.writer.request_project_stop(self.project, "test"), "stopped")
        self.writer.submit_declared(api_writer.DeclaredJob(
            store_steps.Declared("written", {}), lambda _: api_writer.JobOutcome(False, None)))
        self.assertNotIn(self.project, self.writer.served_projects())
        self.ledger = store_layout.ledger_path(self.root, self.project)
        self.assert_no_side_files()

    def assert_no_side_files(self):
        for suffix in ("-wal", "-shm"):
            self.assertFalse(self.ledger.with_name(self.ledger.name + suffix).exists())

    def probe(self):
        return protocol.dispatch_api(self.connected, api_wire.ApiRequest("2", "session.is-open", {
            "project_id": self.project, "session_id": self.session, "generation": "1",
        }), self.runtime, self.registry, self.ports)

    def test_is_open_reads_cleanly_closed_ledger(self):
        before = self.ledger.read_bytes()
        with self.assertRaises(store_layout.LayoutFault) as control:
            store_layout.open_ledger_readonly(self.root, self.project)
        self.assertEqual(control.exception.cause, "no-writer")
        reply = self.probe().response
        self.assertEqual(reply.get("result"), {"state": "open"}, reply)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assert_no_side_files()

    def test_is_open_active_missing_ledger_is_not_ready(self):
        self.ledger.rename(self.ledger.with_suffix(".held"))
        reply = self.probe().response
        self.assertEqual(reply.get("error", {}).get("code"), "E_API_UNAVAILABLE", reply)
        self.assertEqual(reply["error"]["cause"]["kind"], "runtime_not_ready")
