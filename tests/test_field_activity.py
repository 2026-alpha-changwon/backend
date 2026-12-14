"""현장 권장일, 추천 검토와 보고 기간별 집계 경계 검증입니다."""

import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from pydantic import ValidationError

from dto.plan_dto import PlanUpdateRequest
from dto.report_dto import MonthlyReportQuery
from service.activity_service import activity_report, referral_metrics, review_report
from service.contact_recommendation_service import next_check, referral_advice
from service.plan_generation_service import _recommendation
from service.plan_update_service import record_plan_event
from util.errors import ApiError

START = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)


class FieldRecommendationTests(unittest.TestCase):
    def test_korean_calendar_and_contact_match(self):
        contact = dict(result="SUCCESS", occurred_at=START, crisis_detected=False, as_of_at=START + timedelta(days=4),
                       latest_success=True, matches_snapshot=True)
        snapshot = SimpleNamespace(completeness="COMPLETE", stale=False, snapshot_id=uuid4())
        risk = SimpleNamespace(snapshot=snapshot, calculation_status="COMPLETE")
        for grade, day in (("HIGH", 10), ("MEDIUM", 14), ("LOW", 21)):
            snapshot.grade = grade
            data = next_check(contact, risk)
            self.assertEqual(data.recommended_next_check_date, date(2026, 12, day))
            self.assertEqual(data.is_overdue, day == 10)
        for key in ("latest_success", "matches_snapshot"):
            self.assertEqual(next_check({**contact, key: False}, risk).status, "CHECK_REQUIRED")
        snapshot.stale = True
        self.assertEqual(next_check(contact, risk).status, "CHECK_REQUIRED")
        risk.calculation_status = "RUNNING"
        self.assertEqual(next_check(contact, risk).status, "PENDING")
        contact["crisis_detected"] = True
        self.assertEqual(next_check(contact, None).interval_days, 1)
        for result in ("FAILED", "REFUSED"):
            self.assertEqual(next_check({**contact, "result": result}, None).status, "NOT_APPLICABLE")

    def test_grouped_and_manual_actions(self):
        org = {"id": uuid4(), "name": "가상 기관", "services": [
            {"service_type": kind, "service_description": kind}
            for kind in ("CLIMATE_SUPPORT", "VISITING_HEALTH", "MOBILITY_SUPPORT")
        ]}
        codes = ["FALL", "COOLING", "HEATING", "WALKING", "LIGHTING"]
        groups, manual = referral_advice("SAFETY-CHECK-2026-02", codes, [org])
        self.assertEqual([g.question_codes for g in groups], [["FALL"], ["COOLING", "HEATING"], ["WALKING"]])
        self.assertEqual(manual, ["LIGHTING"])
        self.assertEqual(referral_advice("UNKNOWN", codes, [org]), ([], codes))

    def test_only_monitor_changes_for_benefit(self):
        week = date(2026, 12, 7)
        row = {"score": 75, "grade": "HIGH", "next_check_date": week + timedelta(days=7)}
        self.assertEqual(_recommendation(row, week)[0], "MONITOR")
        row["needs_benefit_review"] = True
        self.assertEqual(_recommendation(row, week)[0], "PHONE")
        row["next_check_date"] = week
        self.assertEqual(_recommendation(row, week)[0], "VISIT")

    def test_confirmation_requires_recommendation_history(self):
        body = {"action": "CONFIRM", "request_key": "field-test", "expected_version": 1}
        self.assertFalse(PlanUpdateRequest(**body).evidence_reviewed)
        with self.assertRaises(ValidationError):
            PlanUpdateRequest(**body, evidence_reviewed="true")
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = {"version": None}
        with self.assertRaises(ApiError) as conflict:
            record_plan_event(conn, plan_before=None, plan_after={"id": uuid4(), "version": 2},
                              actor_id=uuid4(), request_id=uuid4(), action="CONFIRMED")
        self.assertEqual(conflict.exception.status_code, 409)
        conn.execute.assert_called_once()


class ActivityTests(unittest.TestCase):
    def test_month_and_deduplication(self):
        for value in ("2026-1", "2026-13", "0000-12", "9999-12"):
            with self.assertRaises(ValidationError):
                MonthlyReportQuery(month=value)
        conn = Mock()
        action = dict(client_id=uuid4(), benefit_id=uuid4(), contact_id=None, contact_link_status="STANDALONE",
                      contact_channel=None, contact_occurred_at=None, action="APPLICATION_ASSISTED", occurred_at=START)
        rows = [dict(action, action_id=uuid4(), occurred_at=START + timedelta(days=d)) for d in (0, 7)]
        rows.append(dict(action, action_id=uuid4(), action="DISCOVERED", contact_id=uuid4(),
                         contact_link_status="LINKED", contact_channel="VISIT", contact_occurred_at=START))
        conn.execute.return_value.fetchall.side_effect = [[], rows, []]
        result = activity_report(conn, {"queried_at": START + timedelta(days=21)})
        self.assertEqual((result.discovered_count, result.visit_discovered_count, result.application_assisted_count),
                         (1, 1, 1))
        self.assertIsNone(result.crisis_acceptance.rate_percent)

    def test_last_confirmations(self):
        conn = Mock()
        rows = [{"evidence_reviewed": i < 3} for i in range(5)]
        conn.execute.return_value.fetchall.side_effect = [rows, rows + [{"evidence_reviewed": None}], []]
        self.assertEqual(review_report(conn, {}).rate_percent, 60)
        mixed = review_report(conn, {})
        self.assertEqual(mixed.unmeasured_count, 1)
        self.assertIsNone(mixed.rate_percent)
        self.assertEqual(review_report(conn, {}).status, "UNAVAILABLE")

    def test_deadline_before_rounding_and_missing_data(self):
        deadline = START + timedelta(hours=72)
        row = dict(client_id=uuid4(), contact_id=uuid4(), occurred_at=START - timedelta(hours=1),
                   status="IN_PROGRESS", requested_at=START + timedelta(hours=4), completed_at=None,
                   crisis_in_period=True, crisis_recorded_at=START, accepted_at=deadline)
        rows = [row, dict(row, accepted_at=deadline + timedelta(microseconds=1)),
                dict(row, accepted_at=None, status="REQUESTED"), dict(row, accepted_at=None, status="REJECTED"),
                dict(row, crisis_recorded_at=None), dict(row, accepted_at=START), dict(row, crisis_in_period=False)]
        items, data = referral_metrics([dict(r, referral_id=uuid4()) for r in rows], deadline + timedelta(days=1))
        self.assertEqual((data.numerator, data.denominator, data.rate_percent), (1, 2, 50))
        self.assertEqual((data.pending_count, data.overdue_pending_count, data.rejected_before_acceptance_count,
                          data.missing_time_count, data.invalid_order_count), (1, 1, 1, 1, 1))
        self.assertEqual((items[0].contact_to_acceptance_hours, items[0].request_to_acceptance_hours), (73, 68))
        self.assertIsNone(items[-1].crisis_measurement)
