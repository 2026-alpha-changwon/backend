"""R05 자동 추천 검증. R05_GENERATION_ROLLBACK_TEST=1을 설정한 changwon_dev에서 실행합니다."""

import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from config.database import get_connection, get_write_connection
from config.settings import get_settings
from main import app
from util.authentication import get_current_user_id, get_current_writer_id
from service import plan_generation_service
from service.plan_update_service import plan_state
from tests import test_plans


class PlanGenerationServiceTests(unittest.TestCase):
    def test_protected_only_scope_creates_one_empty_auto_batch(self):
        worker, organization, older, newer, other_client = (uuid4() for _ in range(5))
        week = date(2026, 11, 30)
        current_time = datetime(2026, 11, 30, tzinfo=timezone.utc)
        policy = plan_generation_service._ranking_policy(worker)
        old_batch = {"id": uuid4(), "as_of_at": current_time, "generation": 2, "ranking_policy": {}}
        new_batch = {"id": uuid4(), "as_of_at": current_time, "generation": 3, "ranking_policy": policy}
        assignments = {client: {"assignment_id": uuid4()} for client in (older, newer, other_client)}
        existing = {
            older: {**assignments[older], "review_status": "CONFIRMED", "batch_policy": {}},
            newer: {**assignments[newer], "review_status": "DEFERRED", "batch_policy": {}},
            other_client: {
                "assignment_id": uuid4(), "review_status": "CONFIRMED", "batch_policy": {},
            },
        }
        connection = Mock()
        connection.execute.return_value.fetchone.return_value = {"as_of_at": current_time}
        with (
            patch.object(plan_generation_service, "_lock_assignments", return_value=assignments),
            patch.object(plan_generation_service, "_lock_plans", return_value=existing),
            patch.object(plan_generation_service, "find_latest_plan_batch", side_effect=[old_batch, new_batch]),
            patch.object(plan_generation_service, "_insert_batch", return_value=new_batch) as insert,
            patch.object(plan_generation_service, "_save_plan") as save,
            patch.object(plan_generation_service, "record_plan_event") as record_event,
            patch.object(plan_generation_service, "recalculate_risk") as recalculate,
        ):
            first = plan_generation_service._generate(connection, worker, organization, week, uuid4())
            repeat = plan_generation_service._generate(connection, worker, organization, week, uuid4())

        self.assertEqual(first, repeat)
        self.assertEqual(first.batch.id, new_batch["id"])
        self.assertEqual((first.created_count, first.refreshed_count, first.preserved_count), (0, 0, 2))
        self.assertEqual([call.args[2] for call in recalculate.call_args_list], [older, newer, older, newer])
        insert.assert_called_once_with(connection, organization, week, current_time, policy)
        save.assert_not_called()
        record_event.assert_not_called()

    def test_same_worker_assignment_uses_the_first_row_from_stable_order(self):
        worker, client_id, first_id, following_id = (uuid4() for _ in range(4))
        connection = Mock()
        first_row = {"client_id": client_id, "assignment_id": first_id}
        connection.execute.side_effect = [
            Mock(**{"fetchall.return_value": [{"id": client_id}]}),
            Mock(**{"fetchall.return_value": [first_row, {**first_row, "assignment_id": following_id}]}),
        ]

        self.assertEqual(plan_generation_service._lock_assignments(connection, worker), {client_id: first_row})
        first_statement, second_statement = connection.execute.call_args_list
        self.assertIn("ORDER BY client.id", first_statement.args[0])
        self.assertIn("ORDER BY visible.id, assignment.starts_at DESC, assignment.id ASC", second_statement.args[0])
        self.assertEqual(second_statement.args[1], {"user_id": worker, "client_ids": [client_id]})


@unittest.skipUnless(
    os.getenv("R05_GENERATION_ROLLBACK_TEST") == "1", "R05 자동 추천 롤백 검증은 명시적으로 실행합니다."
)
class PlanGenerationDatabaseTests(unittest.TestCase):
    def test_generate_recommendations_without_replacing_reviewed_or_manual_plans(self):
        settings = get_settings()
        self.assertTrue(settings.database_url, "기존 API의 DATABASE_URL이 필요합니다.")
        fixture = self.fixture = test_plans.PlanDatabaseTests()
        fixture.org, fixture.district, fixture.dong, fixture.worker, fixture.other_worker = (uuid4() for _ in range(5))
        fixture.plan_ids, fixture.client_ids, fixture.batch_ids = [], [], []
        self.model_id, self.checklist_id = uuid4(), uuid4()
        with fixture.connect() as connection:
            self.assertEqual(connection.execute("SELECT current_database() AS name").fetchone()["name"], "changwon_dev")
            fixture.connection = connection
            self.addCleanup(fixture.verify_rollback)
            self.addCleanup(self.verify_catalog_rollback)
            with connection.transaction(force_rollback=True):
                connection.execute("SET LOCAL lock_timeout = '2s'")
                connection.execute("SET LOCAL statement_timeout = '5s'")
                fixture.now = connection.execute("SELECT transaction_timestamp() AS now").fetchone()["now"]
                fixture.today = fixture.now.astimezone(test_plans.SEOUL).date()
                fixture.week = fixture.today - timedelta(days=fixture.today.weekday())
                fixture.create_scope()
                self.check_generation(settings)

    def check_generation(self, settings):
        fixture = self.fixture
        self.create_model_and_checklist()
        due = fixture.week + timedelta(days=6)
        manual_batch = fixture.create_batch(1, fixture.now - timedelta(minutes=2))
        old_batch = fixture.create_batch(2, fixture.now - timedelta(minutes=1))
        fixture.connection.execute(
            "UPDATE plan_batches SET ranking_policy = %s WHERE id = %s",
            (Jsonb({"source": "AUTO", "scope_worker_id": str(fixture.worker)}), old_batch),
        )
        scheduled_at = fixture.now + timedelta(minutes=5)
        confirmed = fixture.create_plan(old_batch, 7, "VISIT", scheduled_at=scheduled_at)
        deferred = self.review_seed(fixture.create_plan(old_batch, 8, "PHONE"), "DEFERRED", "NOT_STARTED")
        complete = self.review_seed(
            fixture.create_plan(old_batch, 9, "VISIT", scheduled_at=scheduled_at), "CONFIRMED", "CONFIRMED",
        )
        manual = fixture.create_plan(manual_batch, 10, "MONITOR")
        preserved = [confirmed, deferred, complete, manual]
        preserved_ids = [plan["id"] for plan in preserved]
        original_records = self.plan_records(preserved_ids)

        old_recommendation = fixture.create_plan(old_batch, 11, "MONITOR")
        high_due = (old_recommendation["client_id"], old_recommendation["assignment_id"], fixture.worker)
        self.create_snapshot(high_due[0], 88, "HIGH")
        self.create_contact(high_due, due + timedelta(days=1), elapsed_days=2)
        self.create_contact(high_due, due, result="FAILED")

        expectations = {high_due[0]: (88, "VISIT")}
        for score, grade, next_check, expected in (
            (88, "HIGH", due + timedelta(days=1), (88, "MONITOR")),
            (57, "MEDIUM", due, (57, "PHONE")),
            (92, "HIGH", None, (92, "PHONE")),
            (None, None, due, (None, "PHONE")),
            (99, "HIGH", due, (None, "PHONE")),
        ):
            client = self.create_client(fixture.worker)
            self.create_snapshot(client[0], score, grade, stale=score == 99)
            if next_check is not None:
                self.create_contact(client, next_check)
            expectations[client[0]] = expected

        other_client, _, _ = self.create_client(fixture.other_worker)
        ambiguous, _, _ = self.create_client(fixture.worker)
        self.create_assignment(ambiguous, fixture.other_worker)
        with (
            patch.dict(app.dependency_overrides, {get_current_user_id: lambda: fixture.worker}),
            patch("service.plan_generation_service.recalculate_risk") as recalculate,
            patch.dict(app.dependency_overrides, {
                get_connection: fixture.reuse_connection, get_write_connection: fixture.reuse_connection,
            }),
        ):
            self.assertEqual(self.generate(fixture.week, expected=401)["code"], "AUTH_REQUIRED")
            app.dependency_overrides[get_current_writer_id] = lambda: fixture.worker
            for invalid_date in (fixture.week - timedelta(days=7), fixture.week + timedelta(days=1)):
                self.assertEqual(self.generate(invalid_date, expected=422)["code"], "INVALID_REQUEST")
            recalculate.assert_not_called()

            request_key = str(uuid4())
            first = self.generate(fixture.week, request_key=f" {request_key} ")
            self.assertEqual(first["week_start"], fixture.week.isoformat())
            self.assertEqual(first["batch"]["generation"], 3)
            self.assertEqual(self.counts(first), (5, 1, 4, 1))
            calculated_clients = set(expectations) | {plan["client_id"] for plan in preserved}
            self.assertCountEqual([call.args[2] for call in recalculate.call_args_list], calculated_clients)
            self.assertTrue(all(call.kwargs.get("skip_if_unpublished") for call in recalculate.call_args_list))
            self.assertTrue(all(not call.kwargs.get("force") for call in recalculate.call_args_list))
            first_queue = self.queue(fixture.week)
            self.assertEqual(first_queue["batch"], first["batch"])
            self.assertEqual(first_queue["total"], len(expectations) + len(preserved_ids))
            items = {UUID(item["client_id"]): item for item in first_queue["items"]}
            tied = sorted(expectations, key=lambda key: (expectations[key][0] is None, -(expectations[key][0] or 0), key))
            self.assertEqual(list(items)[:len(tied)], tied)
            for rank, client_id in enumerate(tied, 1):
                item = items[client_id]
                score, channel = expectations[client_id]
                self.assertEqual((item["rank"], item["score"], item["recommended_channel"]), (rank, score, channel))
            self.assertEqual(items[high_due[0]]["plan_id"], str(old_recommendation["id"]))
            self.assertEqual(items[high_due[0]]["version"], old_recommendation["version"] + 1)
            for plan in preserved:
                item = items[plan["client_id"]]
                self.assertIsNone(item["rank"])
                self.assertEqual(item["batch_id"], str(plan["batch_id"]))
                origin = fixture.now - timedelta(minutes=2 if plan["batch_id"] == manual_batch else 1)
                self.assertEqual(datetime.fromisoformat(item["batch_as_of_at"]), origin)
            self.assertEqual(self.plan_records(preserved_ids), original_records)

            tracked_ids = self.track_generated(first, first_queue)
            generated_records = self.plan_records(tracked_ids)
            ledger = self.generation_request(request_key)
            self.assertEqual(ledger["result_payload"]["response"], first)
            newest_events = [event for event in generated_records[1] if event["mutation_request_id"] == ledger["id"]]
            self.assertCountEqual([event["action"] for event in newest_events], ["GENERATED"] * 5 + ["REGENERATED"])

            next_week = fixture.week + timedelta(days=7)
            recalculate.reset_mock()
            self.assertEqual(self.generate(fixture.week, request_key=request_key), first)
            conflict = self.generate(next_week, request_key=request_key, expected=409)
            self.assertEqual(conflict["code"], "REQUEST_KEY_CONFLICT")
            recalculate.assert_not_called()

            no_change = self.generate(fixture.week)
            self.assertEqual(no_change["batch"], first["batch"])
            self.assertEqual(self.counts(no_change), (0, 0, 4, 1))
            self.assertEqual(self.plan_records(tracked_ids), generated_records)

            app.dependency_overrides[get_current_writer_id] = lambda: fixture.other_worker
            other = self.generate(fixture.week)
            self.assertEqual(other["batch"]["generation"], 4)
            self.assertEqual(self.counts(other), (1, 0, 0, 1))
            self.assertEqual(self.queue(fixture.week)["batch"], first["batch"])
            self.assertEqual(self.queue(fixture.week)["items"], first_queue["items"])
            app.dependency_overrides[get_current_user_id] = lambda: fixture.other_worker
            other_queue = self.queue(fixture.week)
            self.assertEqual(other_queue["batch"], other["batch"])
            self.assertEqual([item["client_id"] for item in other_queue["items"]], [str(other_client)])
            self.track_generated(other, other_queue)

            future = self.generate(next_week)
            self.assertEqual(self.counts(future), (1, 0, 0, 1))
            future_queue = self.queue(next_week)
            self.assertEqual(future_queue["batch"], future["batch"])
            self.track_generated(future, future_queue)

    def create_model_and_checklist(self):
        fixture = self.fixture
        fixture.connection.execute(
            """
            INSERT INTO risk_models (
                id, version_code, status, normalization_rules, grade_boundaries, recommended_intervals, published_at
            ) VALUES (%s, %s, 'PUBLISHED', '{}', '[]', '[]', %s)
            """,
            (self.model_id, str(self.model_id), fixture.now),
        )
        fixture.connection.execute(
            """
            INSERT INTO checklist_versions (id, version_code, name, effective_from, published_at)
            VALUES (%s, %s, 'R05 자동 추천 검증 양식', %s, %s)
            """,
            (self.checklist_id, str(self.checklist_id), fixture.now - timedelta(days=7), fixture.now - timedelta(days=7)),
        )

    def create_client(self, worker):
        fixture = self.fixture
        client = uuid4()
        fixture.client_ids.append(client)
        fixture.connection.execute(
            """
            INSERT INTO clients (id, organization_id, region_id, client_number, name, source_label)
            VALUES (%s, %s, %s, %s, 'R05 자동 추천 검증 대상자', '가상 자료')
            """,
            (client, fixture.org, fixture.dong, f"R05-{client}"),
        )
        return client, self.create_assignment(client, worker), worker

    def create_assignment(self, client, worker):
        fixture = self.fixture
        assignment = uuid4()
        fixture.connection.execute(
            """
            INSERT INTO client_assignments (id, client_id, worker_id, starts_at, reason)
            VALUES (%s, %s, %s, %s, 'R05 자동 추천 검증 배정')
            """,
            (assignment, client, worker, fixture.now - timedelta(days=3)),
        )
        return assignment

    def create_snapshot(self, client, score, grade, *, stale=False):
        fixture = self.fixture
        run_id = uuid4()
        completeness = "COMPLETE" if grade else "INCOMPLETE"
        fixture.connection.execute(
            """
            INSERT INTO risk_snapshots (
                id, client_id, input_version, risk_model_id, run_id, as_of_at, started_at, calculated_at,
                completeness, score, grade, input_snapshot
            ) VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s, '{}')
            """,
            (uuid4(), client, self.model_id, run_id, fixture.now, fixture.now, fixture.now, completeness, score, grade),
        )
        fixture.connection.execute(
            """
            UPDATE clients
            SET input_version = %s, calculation_status = %s, calculation_run_id = %s,
                calculation_started_at = %s, calculation_finished_at = %s
            WHERE id = %s
            """,
            (2 if stale else 1, completeness, run_id, fixture.now, fixture.now, client),
        )

    def create_contact(self, identity, next_check, *, elapsed_days=1, result="SUCCESS"):
        client, assignment, worker = identity
        fixture = self.fixture
        request_id = uuid4()
        fixture.connection.execute(
            """
            INSERT INTO mutation_requests (id, actor_id, operation, request_key, request_payload, result_payload, completed_at)
            VALUES (%s, %s, 'CONTACT_CREATE', %s, '{}', '{}', %s)
            """,
            (request_id, worker, str(request_id), fixture.now),
        )
        fixture.connection.execute(
            """
            INSERT INTO contact_records (
                id, client_id, worker_id, assignment_id, organization_id, region_id, checklist_version_id,
                channel, result, occurred_at, next_check_date, mutation_request_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'PHONE', %s, %s, %s, %s)
            """,
            (uuid4(), client, worker, assignment, fixture.org, fixture.dong, self.checklist_id, result,
             fixture.now - timedelta(days=elapsed_days), next_check, request_id),
        )

    def review_seed(self, plan, review_status, execution_status):
        connection = self.fixture.connection
        reviewed = connection.execute(
            """
            UPDATE care_plans SET review_status = %s, execution_status = %s, defer_reason = %s
            WHERE id = %s RETURNING *
            """,
            (review_status, execution_status, "시험 보류" if review_status == "DEFERRED" else None, plan["id"]),
        ).fetchone()
        connection.execute(
            "UPDATE care_plan_events SET after_state = %s WHERE plan_id = %s",
            (Jsonb(plan_state(reviewed)), plan["id"]),
        )
        return reviewed

    def plan_records(self, ids):
        connection = self.fixture.connection
        plans = connection.execute("SELECT * FROM care_plans WHERE id = ANY(%s) ORDER BY id", (ids,)).fetchall()
        events = connection.execute(
            "SELECT * FROM care_plan_events WHERE plan_id = ANY(%s) ORDER BY plan_id, plan_version", (ids,),
        ).fetchall()
        return plans, events

    def generate(self, week, *, request_key=None, expected=200):
        return self.fixture.request(
            "POST", "/plans/generate", payload={"week_start": week.isoformat(), "request_key": request_key or str(uuid4())},
            expected=expected,
        )

    def queue(self, week):
        return self.fixture.request("GET", "/plans", params={"week_start": week.isoformat()})

    def generation_request(self, key):
        return self.fixture.connection.execute(
            """
            SELECT id, result_payload FROM mutation_requests
            WHERE actor_id = %s AND operation = 'PLAN_GENERATE' AND request_key = %s
            """,
            (self.fixture.worker, key),
        ).fetchone()

    @staticmethod
    def counts(result):
        return tuple(result[key] for key in ("created_count", "refreshed_count", "preserved_count", "skipped_ambiguous_count"))

    def track_generated(self, result, queue):
        self.fixture.batch_ids.append(UUID(result["batch"]["id"]))
        ids = [UUID(item["plan_id"]) for item in queue["items"] if item["rank"] is not None]
        self.fixture.plan_ids.extend(ids)
        return ids

    def verify_catalog_rollback(self):
        with self.fixture.connect() as connection, connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            row = connection.execute(
                """
                SELECT EXISTS (SELECT 1 FROM risk_models WHERE id = %s)
                    OR EXISTS (SELECT 1 FROM risk_snapshots WHERE risk_model_id = %s)
                    OR EXISTS (SELECT 1 FROM checklist_versions WHERE id = %s) AS remaining
                """,
                (self.model_id, self.model_id, self.checklist_id),
            ).fetchone()
            self.assertFalse(row["remaining"])


if __name__ == "__main__":
    unittest.main()
