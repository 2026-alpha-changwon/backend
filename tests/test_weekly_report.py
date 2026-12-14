"""R11 요청 검증과 R11_ROLLBACK_TEST=1로 실행하는 집계 통합 검증입니다."""

import os
import unittest
from datetime import datetime, time, timedelta
from unittest.mock import Mock, patch

from service.activity_service import activity_report, review_report
from uuid import uuid4

from config.database import get_connection
from config.settings import get_settings
from dto.report_dto import WeeklyReportData, WeeklyReportQuery
from main import app
from tests import test_clients, test_plans


class WeeklyReportRequestTests(test_clients.APIRequestCase):
    def test_query_accepts_a_monday_without_scope_override(self):
        for params in ({}, {"week_start": "2026-12-13"}, {"week_start": "2026-12-14T00:00:00"}, {
            "week_start": "2026-12-14", "worker_id": str(uuid4()),
        }, {"week_start": "9999-12-27"}):
            with self.subTest(params=params):
                self.assert_error("/reports/weekly", 422, "INVALID_REQUEST", params)

    def test_request_uses_current_worker(self):
        connection = Mock()
        connection.execute.return_value.fetchall.return_value = []
        report = WeeklyReportData.model_validate({
            "activity": activity_report(connection, {"queried_at": None}),
            "evidence_review": review_report(connection, {}),
            "week_start": "2026-12-14", "period_start": "2026-12-14T00:00:00+09:00",
            "period_end": "2026-12-21T00:00:00+09:00", "queried_at": "2026-12-14T09:00:00+09:00",
            "snapshot_id": None, "baseline_at": None, "policy_version": None, "assigned_count": None,
            "eligible_count": None, "excluded_count": None, "exclusion_counts": None, "numerator": None,
            "denominator": None, "rate_percent": None, "status": "UNAVAILABLE", "unavailable_reason": "NO_BASELINE",
        })
        with patch("handler.report_handler.report_service.get_weekly_report", return_value=report) as service:
            data = self.get_data("/reports/weekly", {"week_start": "2026-12-14"})
        self.assertEqual(data["unavailable_reason"], "NO_BASELINE")
        self.assertIsNone(data["denominator"])
        service.assert_called_once_with(None, self.user_id, WeeklyReportQuery(week_start="2026-12-14"))


@unittest.skipUnless(os.getenv("R11_ROLLBACK_TEST") == "1", "R11 롤백 통합 검증은 명시적으로 실행합니다.")
class WeeklyReportDatabaseTests(unittest.TestCase):
    def test_frozen_counts_and_contact_boundaries(self):
        settings = get_settings()
        self.assertTrue(settings.database_url, "기존 API의 DATABASE_URL이 필요합니다.")
        fixture = test_plans.PlanDatabaseTests()
        fixture.org, fixture.district, fixture.dong, fixture.worker, fixture.other_worker = [uuid4() for _ in range(5)]
        self.fixture = fixture
        self.checklist_id, self.model_id = uuid4(), uuid4()
        with fixture.connect() as connection, connection.transaction(force_rollback=True):
            self.assertEqual(connection.execute("SELECT current_database() AS name").fetchone()["name"], "changwon_dev")
            connection.execute("SET LOCAL lock_timeout = '2s'")
            connection.execute("SET LOCAL statement_timeout = '5s'")
            connection.execute("SET LOCAL TIME ZONE 'Asia/Seoul'")
            fixture.connection = connection
            fixture.now = connection.execute("SELECT transaction_timestamp() AS now").fetchone()["now"]
            fixture.today = fixture.now.astimezone(test_plans.SEOUL).date()
            fixture.week = fixture.today - timedelta(days=fixture.today.weekday() + 7)
            fixture.create_scope()
            self.start = datetime.combine(fixture.week, time.min, tzinfo=test_plans.SEOUL)
            self.end = self.start + timedelta(days=7)
            self.create_rules()
            auth_settings = settings.model_copy(update={"dev_user_id": fixture.worker})
            with (
                patch("util.authentication.get_settings", return_value=auth_settings),
                patch.dict(app.dependency_overrides, {get_connection: fixture.reuse_connection}),
            ):
                self.check_report()

    def create_rules(self):
        connection = self.fixture.connection
        published_at = self.start - timedelta(days=2)
        connection.execute(
            """
            INSERT INTO risk_models (
                id, version_code, status, normalization_rules, grade_boundaries, recommended_intervals, published_at
            ) VALUES (%s, %s, 'PUBLISHED', '{}'::jsonb, '[]'::jsonb, '[]'::jsonb, %s)
            """,
            (self.model_id, f"R11-{self.model_id}", published_at),
        )
        connection.execute(
            """
            INSERT INTO checklist_versions (id, version_code, name, effective_from, published_at)
            VALUES (%s, %s, 'R11 롤백 검증 양식', %s, %s)
            """,
            (self.checklist_id, f"R11-{self.checklist_id}", published_at, published_at),
        )

    def create_baseline(self, worker, baseline_start):
        snapshot_id = uuid4()
        self.fixture.connection.execute(
            """
            INSERT INTO weekly_snapshots (
                id, created_at, organization_id, worker_id, week_start, period_start, period_end,
                baseline_at, policy_version, policy_snapshot
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'R11-ROLLBACK', '{}'::jsonb)
            """,
            (snapshot_id, baseline_start, self.fixture.org, worker, baseline_start.date(), baseline_start,
             baseline_start + timedelta(days=7), baseline_start),
        )
        return snapshot_id

    def add_member(self, snapshot_id, rank=None, exclusion_reason=None):
        fixture = self.fixture
        connection = fixture.connection
        client_id, assignment_id = uuid4(), uuid4()
        connection.execute(
            """
            INSERT INTO clients (id, organization_id, region_id, client_number, name, source_label)
            VALUES (%s, %s, %s, %s, 'R11 롤백 검증 대상자', '가상 자료')
            """,
            (client_id, fixture.org, fixture.dong, f"R11-{client_id}"),
        )
        connection.execute(
            """
            INSERT INTO client_assignments (id, client_id, worker_id, starts_at, reason)
            VALUES (%s, %s, %s, %s, 'R11 롤백 검증 배정')
            """,
            (assignment_id, client_id, fixture.worker, self.start - timedelta(days=2)),
        )
        score = 90 - rank if rank is not None else None
        risk_id = uuid4() if rank is not None else None
        if risk_id is not None:
            before_start = self.start - timedelta(minutes=1)
            connection.execute(
                """
                INSERT INTO risk_snapshots (
                    id, created_at, client_id, input_version, risk_model_id, run_id, as_of_at,
                    started_at, calculated_at, completeness, score, grade, input_snapshot
                ) VALUES (%s, %s, %s, 1, %s, %s, %s, %s, %s, 'COMPLETE', %s, 'HIGH', '{}'::jsonb)
                """,
                (risk_id, before_start, client_id, self.model_id, uuid4(), before_start, before_start, before_start, score),
            )
        connection.execute(
            """
            INSERT INTO weekly_members (
                id, created_at, weekly_snapshot_id, client_id, assignment_id, region_id, risk_snapshot_id,
                score, grade, rank, selected_top20, exclusion_reason
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (uuid4(), self.start, snapshot_id, client_id, assignment_id, fixture.dong, risk_id, score,
             "HIGH" if rank is not None else None, rank, rank is not None and rank <= 2, exclusion_reason),
        )
        return client_id, assignment_id

    def create_contact(self, member, worker, occurred_at, *, result="SUCCESS", channel="PHONE", created_at=None):
        fixture = self.fixture
        client_id, assignment_id = member
        request_id = uuid4()
        fixture.connection.execute(
            """
            INSERT INTO mutation_requests (
                id, actor_id, operation, request_key, request_payload, result_payload, completed_at
            ) VALUES (%s, %s, 'CONTACT_CREATE', %s, '{}'::jsonb, '{}'::jsonb, %s)
            """,
            (request_id, worker, str(request_id), fixture.now),
        )
        fixture.connection.execute(
            """
            INSERT INTO contact_records (
                id, created_at, client_id, worker_id, assignment_id, organization_id, region_id, checklist_version_id,
                channel, result, occurred_at, next_check_date, mutation_request_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (uuid4(), created_at or fixture.now, client_id, worker, assignment_id, fixture.org, fixture.dong, self.checklist_id,
             channel, result, occurred_at, occurred_at.date(), request_id),
        )

    def check_report(self):
        fixture = self.fixture
        params = {"week_start": fixture.week}
        self.create_baseline(fixture.other_worker, self.start)
        missing = fixture.request("GET", "/reports/weekly", params=params)
        self.assertEqual((missing["status"], missing["unavailable_reason"]), ("UNAVAILABLE", "NO_BASELINE"))
        self.assertIsNone(missing["denominator"])

        snapshot = self.create_baseline(fixture.worker, self.start)
        members = [self.add_member(snapshot, rank) for rank in range(1, 7)]
        self.add_member(snapshot, exclusion_reason="NOT_CALCULATED")
        self.add_member(snapshot, exclusion_reason="EXPIRED")
        before = fixture.request("GET", "/reports/weekly", params=params)
        self.assertEqual((before["numerator"], before["denominator"], before["rate_percent"]), (0, 2, 0))

        first_client, first_assignment = members[0]
        handoff, new_assignment = self.start + timedelta(days=2), uuid4()
        fixture.connection.execute("UPDATE client_assignments SET ends_at = %s WHERE id = %s", (handoff, first_assignment))
        fixture.connection.execute(
            """
            INSERT INTO client_assignments (id, client_id, worker_id, starts_at, reason)
            VALUES (%s, %s, %s, %s, 'R11 롤백 검증 인계')
            """,
            (new_assignment, first_client, fixture.other_worker, handoff),
        )
        fixture.connection.execute("UPDATE clients SET input_version = input_version + 1 WHERE id = %s", (first_client,))
        self.create_contact((first_client, new_assignment), fixture.other_worker, handoff)
        self.create_contact((first_client, new_assignment), fixture.other_worker, handoff, channel="VISIT")
        self.create_contact(members[1], fixture.worker, self.start - timedelta(microseconds=1))
        self.create_contact(members[1], fixture.worker, self.end)
        self.create_contact(members[1], fixture.worker, self.start, result="FAILED")
        self.create_contact(members[1], fixture.worker, self.start, created_at=fixture.now + timedelta(seconds=1))
        self.create_contact(members[2], fixture.worker, self.start)
        result = fixture.request("GET", "/reports/weekly", params=params)
        self.assertEqual(result["snapshot_id"], str(snapshot))
        self.assertEqual(result["baseline_at"], self.start.isoformat())
        self.assertEqual((result["numerator"], result["denominator"], result["rate_percent"]), (1, 2, 50))
        self.assertEqual((result["assigned_count"], result["eligible_count"], result["excluded_count"]), (8, 6, 2))
        self.assertEqual(result["exclusion_counts"], {"NOT_CALCULATED": 1, "EXPIRED": 1})

        self.create_contact(members[1], fixture.worker, self.start, channel="VISIT")
        boundary = fixture.request("GET", "/reports/weekly", params=params)
        self.assertEqual((boundary["numerator"], boundary["denominator"], boundary["rate_percent"]), (2, 2, 100))

        empty_start = self.start - timedelta(days=7)
        self.create_baseline(fixture.worker, empty_start)
        empty = fixture.request("GET", "/reports/weekly", params={"week_start": empty_start.date()})
        self.assertEqual((empty["numerator"], empty["denominator"], empty["rate_percent"]), (0, 0, None))
        self.assertEqual((empty["status"], empty["unavailable_reason"]), ("UNAVAILABLE", "NO_ELIGIBLE_MEMBERS"))
