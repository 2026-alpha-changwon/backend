"""R04 요청 검증과 R04_ROLLBACK_TEST=1로 실행하는 changwon_dev 통합 검증입니다."""

import os
import unittest
from datetime import datetime, time, timedelta
from unittest.mock import MagicMock, patch
from uuid import uuid4

from psycopg.types.json import Jsonb

from config.database import get_connection
from config.settings import get_settings
from dto.dashboard_dto import DashboardData, DashboardQuery
from main import app
from service.dashboard_service import get_dashboard
from tests import test_clients, test_plans


class DashboardRequestTests(test_clients.APIRequestCase):
    def test_week_start_must_be_a_monday_date(self):
        for params in ({}, {"week_start": "2026-12-08"}, {"week_start": "2026-12-07T00:00:00"}, {
            "week_start": "2026-12-07", "worker_id": str(uuid4()),
        }):
            with self.subTest(params=params):
                self.assert_error("/dashboard", 422, "INVALID_REQUEST", params)

    def test_dashboard_passes_the_current_user_and_week(self):
        result = DashboardData.model_validate({
            "week_start": "2026-12-07", "queried_at": "2026-12-07T12:00:00+09:00",
            "assigned_count": 0, "unchecked_count": 0, "needs_benefit_review_count": 0,
            "risk_grade_counts": {"LOW": 0, "MEDIUM": 0, "HIGH": 0, "UNKNOWN": 0},
            "plan_counts": {"VISIT": 0, "PHONE": 0, "MONITOR": 0},
        })
        with patch("handler.dashboard_handler.dashboard_service.get_dashboard", return_value=result) as dashboard:
            data = self.get_data("/dashboard", {"week_start": "2026-12-07"})
        self.assertEqual(data["assignment_scope"], "CURRENT_ASSIGNMENT")
        self.assertEqual(data["unchecked_rule"], "NO_SUCCESS_IN_SELECTED_WEEK")
        self.assertEqual(data["data_mode"], "DEMO")
        dashboard.assert_called_once_with(None, self.user_id, DashboardQuery(week_start="2026-12-07"))

    def test_no_clients_and_no_plans_returns_zero_counts(self):
        connection = MagicMock()
        context = connection.execute.return_value
        context.fetchone.return_value = {
            "organization_id": uuid4(), "queried_at": datetime.fromisoformat("2026-12-07T12:00:00+09:00"),
        }
        context.fetchall.return_value = []
        with patch("service.dashboard_service.count_weekly_plans_by_channel", return_value={
            "VISIT": 0, "PHONE": 0, "MONITOR": 0,
        }):
            response = get_dashboard(connection, self.user_id, DashboardQuery(week_start="2026-12-07"))
        self.assertEqual((response.assigned_count, response.unchecked_count, response.needs_benefit_review_count),
                         (0, 0, 0))
        self.assertEqual(response.risk_grade_counts.model_dump(), {"LOW": 0, "MEDIUM": 0, "HIGH": 0, "UNKNOWN": 0})
        self.assertEqual(response.plan_counts.model_dump(), {"VISIT": 0, "PHONE": 0, "MONITOR": 0})


@unittest.skipUnless(os.getenv("R04_ROLLBACK_TEST") == "1", "R04 롤백 통합 검증은 명시적으로 실행합니다.")
class DashboardDatabaseTests(unittest.TestCase):
    def test_counts_match_current_scope_and_week_windows(self):
        settings = get_settings()
        self.assertTrue(settings.database_url, "기존 API의 DATABASE_URL이 필요합니다.")
        fixture = test_plans.PlanDatabaseTests()
        fixture.org, fixture.district, fixture.dong, fixture.worker, fixture.other_worker = [uuid4() for _ in range(5)]
        fixture.plan_ids, fixture.client_ids, fixture.batch_ids = [], [], []
        self.fixture = fixture
        self.model_id, self.checklist_id = uuid4(), uuid4()
        self.benefit_ids = []
        with fixture.connect() as connection:
            self.assertEqual(
                connection.execute("SELECT current_database() AS name").fetchone()["name"], "changwon_dev",
            )
            fixture.connection = connection
            self.addCleanup(self.verify_rollback)
            with connection.transaction(force_rollback=True):
                connection.execute("SET LOCAL lock_timeout = '2s'")
                connection.execute("SET LOCAL statement_timeout = '5s'")
                fixture.now = connection.execute("SELECT transaction_timestamp() AS now").fetchone()["now"]
                fixture.today = fixture.now.astimezone(test_plans.SEOUL).date()
                fixture.week = fixture.today - timedelta(days=fixture.today.weekday())
                fixture.create_scope()
                self.create_fixtures()
                auth_settings = settings.model_copy(update={"dev_user_id": fixture.worker})
                with (
                    patch("util.authentication.get_settings", return_value=auth_settings),
                    patch("service.risk_inputs.get_settings", return_value=settings.model_copy(update={"cache_dir": None})),
                    patch.dict(app.dependency_overrides, {get_connection: fixture.reuse_connection}),
                ):
                    self.check_counts()

    def create_fixtures(self):
        fixture = self.fixture
        connection = fixture.connection
        start = datetime.combine(fixture.week, time.min, tzinfo=test_plans.SEOUL)
        manual = fixture.create_batch(1, fixture.now - timedelta(minutes=2))
        own = self.create_automatic_batch(2, fixture.now - timedelta(minutes=1), fixture.worker)
        other = self.create_automatic_batch(3, fixture.now - timedelta(seconds=1), fixture.other_worker)
        future = self.create_automatic_batch(4, fixture.now + timedelta(days=1), fixture.worker)
        visit = fixture.create_plan(manual, 1, "VISIT", scheduled_at=start)
        phone = fixture.create_plan(own, 1, "PHONE")
        monitor = fixture.create_plan(own, 2, "MONITOR")
        incomplete = fixture.create_plan(other, 1, "VISIT")
        stale = fixture.create_plan(future, 1, "PHONE")
        hidden = fixture.create_plan(other, 2, "VISIT", worker=fixture.other_worker)
        connection.execute(
            "UPDATE client_assignments SET starts_at = %s WHERE client_id = ANY(%s)",
            (fixture.now - timedelta(days=14), fixture.client_ids),
        )
        connection.execute(
            "UPDATE client_assignments SET ends_at = %s WHERE client_id = %s AND worker_id = %s",
            (fixture.now, hidden["client_id"], fixture.worker),
        )
        connection.execute(
            """
            INSERT INTO risk_models (
                id, version_code, status, normalization_rules, grade_boundaries, recommended_intervals, published_at
            ) VALUES (%s, %s, 'PUBLISHED', '{}'::jsonb, '[]'::jsonb, '[]'::jsonb, %s)
            """,
            (self.model_id, f"R04-{self.model_id}", fixture.now),
        )
        self.create_snapshot(visit["client_id"], "HIGH")
        self.create_snapshot(phone["client_id"], "MEDIUM")
        self.create_snapshot(monitor["client_id"], "LOW")
        self.create_snapshot(incomplete["client_id"], None)
        self.create_snapshot(stale["client_id"], "HIGH", stale=True)
        self.create_snapshot(hidden["client_id"], "HIGH")

        connection.execute(
            """
            INSERT INTO checklist_versions (id, version_code, name, effective_from, published_at)
            VALUES (%s, %s, 'R04 롤백 검증 양식', %s, %s)
            """,
            (self.checklist_id, f"R04-{self.checklist_id}", fixture.now, fixture.now),
        )
        self.create_contact(visit, "SUCCESS", start)
        self.create_contact(phone, "SUCCESS", start - timedelta(microseconds=1))
        self.create_contact(phone, "FAILED", start)
        self.create_contact(monitor, "SUCCESS", fixture.now)
        self.create_contact(incomplete, "REFUSED", start)
        self.create_contact(stale, "SUCCESS", fixture.now + timedelta(microseconds=1))
        self.create_benefit(visit["client_id"], "NEEDS_REVIEW")
        self.create_benefit(visit["client_id"], "NEEDS_REVIEW")
        self.create_benefit(phone["client_id"], "GUIDED")
        self.create_benefit(hidden["client_id"], "NEEDS_REVIEW")

    def create_automatic_batch(self, generation, as_of_at, worker):
        fixture = self.fixture
        batch = fixture.create_batch(generation, as_of_at)
        fixture.connection.execute(
            "UPDATE plan_batches SET ranking_policy = %s WHERE id = %s",
            (Jsonb({"source": "AUTO", "scope_worker_id": str(worker)}), batch),
        )
        return batch

    def create_snapshot(self, client_id, grade, *, stale=False):
        connection = self.fixture.connection
        as_of_at = self.fixture.now
        run_id = uuid4()
        completeness = "COMPLETE" if grade else "INCOMPLETE"
        input_snapshot = Jsonb({"external_inputs": [{"field": "weather_alerts"}] if stale else []})
        connection.execute(
            """
            INSERT INTO risk_snapshots (
                id, client_id, input_version, risk_model_id, run_id, as_of_at, started_at, calculated_at,
                completeness, score, grade, input_snapshot
            ) VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (uuid4(), client_id, self.model_id, run_id, as_of_at, as_of_at, as_of_at,
             completeness, {"LOW": 10, "MEDIUM": 50, "HIGH": 80}.get(grade), grade, input_snapshot),
        )
        connection.execute(
            """
            UPDATE clients SET calculation_status = %s, calculation_run_id = %s
            WHERE id = %s
            """,
            (completeness, run_id, client_id),
        )

    def create_contact(self, plan, result, occurred_at):
        fixture = self.fixture
        connection = fixture.connection
        request_id = uuid4()
        connection.execute(
            """
            INSERT INTO mutation_requests (
                id, actor_id, operation, request_key, request_payload, result_payload, completed_at
            ) VALUES (%s, %s, 'CONTACT_CREATE', %s, '{}'::jsonb, '{}'::jsonb, %s)
            """,
            (request_id, fixture.worker, str(request_id), fixture.now),
        )
        connection.execute(
            """
            INSERT INTO contact_records (
                id, client_id, worker_id, assignment_id, organization_id, region_id, checklist_version_id,
                channel, result, occurred_at, next_check_date, mutation_request_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'PHONE', %s, %s, %s, %s)
            """,
            (uuid4(), plan["client_id"], fixture.worker, plan["assignment_id"], fixture.org, fixture.dong,
             self.checklist_id, result, occurred_at, occurred_at.astimezone(test_plans.SEOUL).date(), request_id),
        )

    def create_benefit(self, client_id, status):
        connection = self.fixture.connection
        benefit_id = uuid4()
        self.benefit_ids.append(benefit_id)
        connection.execute(
            """
            INSERT INTO benefits (id, name, type, source_system, external_id)
            VALUES (%s, 'R04 롤백 검증 혜택', 'CARE', 'TEST', %s)
            """,
            (benefit_id, str(benefit_id)),
        )
        connection.execute(
            "INSERT INTO client_benefits (id, client_id, benefit_id, support_status) VALUES (%s, %s, %s, %s)",
            (uuid4(), client_id, benefit_id, status),
        )

    def check_counts(self):
        fixture = self.fixture
        params = {"week_start": fixture.week}
        current = fixture.request("GET", "/dashboard", params=params)
        self.assertEqual(current["assigned_count"], 5)
        self.assertEqual(current["unchecked_count"], 3)
        self.assertEqual(current["needs_benefit_review_count"], 1)
        self.assertEqual(current["risk_grade_counts"], {"LOW": 1, "MEDIUM": 1, "HIGH": 1, "UNKNOWN": 2})
        self.assertEqual(current["plan_counts"], {"VISIT": 1, "PHONE": 1, "MONITOR": 1})
        self.assertEqual(fixture.request("GET", "/clients")["total"], current["assigned_count"])
        unchecked = fixture.request("GET", "/clients", params={"unchecked_week_start": fixture.week})
        self.assertEqual(unchecked["total"], current["unchecked_count"])
        needs_review = fixture.request("GET", "/clients", params={"needs_benefit_review": "true"})
        self.assertEqual(needs_review["total"], current["needs_benefit_review_count"])
        for grade, count in current["risk_grade_counts"].items():
            recipients = fixture.request("GET", "/clients", params={"current_risk_grade": grade})
            self.assertEqual(count, recipients["total"])
        for channel, count in current["plan_counts"].items():
            plans = fixture.request("GET", "/plans", params={**params, "channel": channel})
            self.assertEqual(count, plans["total"])

        previous = fixture.request("GET", "/dashboard", params={"week_start": fixture.week - timedelta(days=7)})
        self.assertEqual(previous["unchecked_count"], 4)
        self.assertEqual(previous["risk_grade_counts"], current["risk_grade_counts"])
        self.assertEqual(previous["plan_counts"], {"VISIT": 0, "PHONE": 0, "MONITOR": 0})

    def verify_rollback(self):
        self.fixture.verify_rollback()
        with self.fixture.connect() as connection, connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            for table, ids in (
                ("risk_models", [self.model_id]), ("checklist_versions", [self.checklist_id]),
                ("benefits", self.benefit_ids),
            ):
                if ids:
                    row = connection.execute(f"SELECT count(*) AS count FROM {table} WHERE id = ANY(%s)", (ids,)).fetchone()
                    self.assertEqual(row["count"], 0, table)


if __name__ == "__main__":
    unittest.main()
