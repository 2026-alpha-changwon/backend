"""R08 입력과 지원 상태, 선택 실행하는 PostgreSQL 롤백 검증입니다."""

import os
import unittest
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from config.database import get_connection, get_write_connection
from config.settings import get_settings
from dto.benefit_dto import BenefitSupportState, ClientBenefitActionRequest
from main import app
from service.benefit_service import (
    _jurisdiction, _next_state, _saved_screening, list_client_benefits, record_client_benefit_action,
)
from service.client_service import get_client
from tests import test_plans
from tests.test_benefit_screening import PENSION_RULES, RULES, pension_evidence
from util.authentication import get_current_user_id, get_current_writer_id
from util.errors import ApiError


def action_input(action, version, **fields):
    return ClientBenefitActionRequest(request_key=str(uuid4()), action=action, expected_version=version, **fields)


class BenefitInputTests(unittest.TestCase):
    def test_action_inputs(self):
        with self.assertRaises(ValidationError):
            ClientBenefitActionRequest(request_key="K1", action="GUIDED")
        with self.assertRaises(ValidationError):
            action_input("DEFERRED", 1, reason=" ")
        with self.assertRaises(ValidationError):
            action_input("RECEIPT_VERIFIED", 1, receipt_status="CONFIRMED", receipt_evidence="")
        with self.assertRaises(ValidationError):
            action_input("APPLIED", 1, receipt_status="CONFIRMED")
        with self.assertRaises(ValidationError):
            action_input(
                "RECEIPT_VERIFIED", 1, receipt_status="CONFIRMED", receipt_evidence="확인 근거",
                receipt_verified_at="2026-12-07T10:00:00",
            )
        with self.assertRaises(ValidationError):
            action_input("GUIDED", "1")

    def test_progress_and_receipt_remain_independent(self):
        actor = uuid4()
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        applied = BenefitSupportState(
            support_status="APPLIED", resume_status=None, receipt_status="UNKNOWN", receipt_evidence=None,
            receipt_verified_at=None, receipt_verified_by=None, first_discovered_at=None, first_discovered_by=None,
        )
        self.assertEqual(_next_state(applied, action_input("GUIDED", 1), now, actor), applied)
        deferred = _next_state(applied, action_input("DEFERRED", 2, reason="일정 조정"), now, actor)
        verified = _next_state(deferred, action_input(
            "RECEIPT_VERIFIED", 3, receipt_status="NOT_RECEIVING", receipt_evidence="기관에 확인",
            receipt_verified_at=now,
        ), now, actor)
        self.assertEqual(verified.support_status, "DEFERRED")
        self.assertEqual(verified.resume_status, "APPLIED")
        self.assertEqual(verified.receipt_verified_by, actor)
        resumed = _next_state(verified, action_input("RESUMED", 4), now, actor)
        self.assertEqual(resumed.support_status, "APPLIED")
        self.assertEqual(resumed.receipt_status, "NOT_RECEIVING")

    def test_saved_screening_becomes_stale_on_korean_birthday(self):
        rule_id = uuid4()
        guidance = {"benefit_version_id": str(rule_id)}
        birth_date = date(1961, 12, 7)
        saved = _saved_screening({
            "benefit_version_id": rule_id, "rule_version": "test", "status": "INCOMPLETE",
            "reason": "담당자 확인 필요", "missing_conditions": ["확인 필요 조건"], "input_version": 1,
            "screened_at": "2026-12-06T14:59:00+00:00", "input_snapshot": {"client": {"birth_date": birth_date.isoformat()}},
        }, guidance, {"birth_date": birth_date, "input_version": 1, "evaluated_on": date(2026, 12, 7)})
        self.assertEqual(saved.evaluated_on, date(2026, 12, 6))
        self.assertEqual(saved.age, 64)
        self.assertTrue(saved.stale)

    def test_verified_receipt_can_only_be_reversed_by_explicit_correction(self):
        actor = uuid4()
        now = datetime(2026, 12, 13, tzinfo=timezone.utc)
        confirmed = BenefitSupportState(
            support_status="APPLIED", resume_status=None, receipt_status="CONFIRMED", receipt_evidence="초기 근거",
            receipt_verified_at=now - timedelta(days=1), receipt_verified_by=actor,
            first_discovered_at=None, first_discovered_by=None,
        )
        evidence = {"receipt_status": "NOT_RECEIVING", "receipt_evidence": "기관 신규 확인", "receipt_verified_at": now}
        with self.assertRaises(ValidationError):
            action_input("RECEIPT_CORRECTED", 1, **evidence)
        with self.assertRaises(ApiError) as rejected:
            _next_state(confirmed, action_input("RECEIPT_VERIFIED", 1, **evidence), now, actor)
        self.assertEqual(rejected.exception.code, "BENEFIT_RECEIPT_CORRECTION_REQUIRED")
        self.assertEqual(_next_state(confirmed, action_input("GUIDED", 1), now, actor), confirmed)
        correction = action_input("RECEIPT_CORRECTED", 1, reason="이전 기관 확인 정정", **evidence)
        corrected = _next_state(confirmed, correction, now, actor)
        self.assertEqual(corrected.receipt_status, "NOT_RECEIVING")
        self.assertEqual(corrected.support_status, "APPLIED")
        self.assertEqual(corrected.receipt_evidence, "기관 신규 확인")
        with self.assertRaises(ApiError):
            _next_state(corrected, correction, now, actor)

    def test_saved_application_timing_becomes_stale_on_korean_month_boundary(self):
        rule_id = uuid4()
        birth_date = date(1962, 1, 15)
        saved = _saved_screening({
            "benefit_version_id": rule_id, "rule_version": "PENSION-test", "status": "INCOMPLETE",
            "reason": "담당자 확인 필요", "missing_conditions": [], "input_version": 1,
            "screened_at": "2026-11-30T14:59:00+00:00",
            "input_snapshot": {"client": {"birth_date": birth_date.isoformat()}, "assessment": {}},
        }, {"benefit_version_id": rule_id, "candidate_rules": PENSION_RULES},
            {"birth_date": birth_date, "input_version": 1, "evaluated_on": date(2026, 12, 1)})
        self.assertEqual(saved.age, 64)
        self.assertTrue(saved.stale)

    def test_jurisdiction_preserves_ambiguous_mapping(self):
        class RegionCodes:
            def __init__(self, code):
                self.code = code

            def execute(self, query, params):
                return self

            def fetchall(self):
                return [{"code_system": "MOIS_LEGAL_DONG", "code": self.code}]

        client = {"region_id": uuid4(), "region_name": "확인 대상 지역", "evaluated_on": date(2026, 12, 13)}
        self.assertEqual(_jurisdiction(RegionCodes("4812710700"), client).administrative_dongs[0].code, "4812755000")
        ambiguous = _jurisdiction(RegionCodes("4812710400"), client)
        self.assertEqual(ambiguous.status, "AMBIGUOUS")
        self.assertEqual({dong.code for dong in ambiguous.administrative_dongs}, {"4812751000", "4812754500"})
        self.assertEqual(_jurisdiction(RegionCodes("0000000000"), client).status, "UNKNOWN")


@unittest.skipUnless(os.getenv("R08_ROLLBACK_TEST") == "1", "R08 롤백 통합 검증은 명시적으로 실행합니다.")
class BenefitDatabaseTests(unittest.TestCase):
    request = test_plans.PlanDatabaseTests.request

    def test_guidance_actions_scope_idempotency_and_rollback(self):
        self.org, self.district, self.dong, self.worker, self.other_worker = [uuid4() for _ in range(5)]
        self.client_id, self.benefit_id, self.rule_id = [uuid4() for _ in range(3)]
        self.db_url = get_settings().database_url
        self.assertTrue(self.db_url, "기존 API의 DATABASE_URL이 필요합니다.")
        with self.connect() as connection:
            self.assertEqual(connection.execute("SELECT current_database() AS name").fetchone()["name"], "changwon_dev")
            self.connection = connection
            with connection.transaction(force_rollback=True):
                connection.execute("SET LOCAL lock_timeout = '2s'")
                connection.execute("SET LOCAL statement_timeout = '5s'")
                self.now = connection.execute("SELECT transaction_timestamp() AS now").fetchone()["now"]
                self.today = self.now.astimezone(ZoneInfo("Asia/Seoul")).date()
                test_plans.PlanDatabaseTests.create_scope(self)
                self.create_client_and_guidance()
                self.check_actions()
                self.check_receipt_correction()

        with self.connect() as connection:
            for relation, key in (
                ("clients", self.client_id), ("benefits", self.benefit_id), ("client_benefits", self.client_benefit_id),
                ("benefit_actions", self.action_id), ("benefit_screenings", self.screening_id),
            ):
                count = connection.execute(f"SELECT count(*) AS count FROM {relation} WHERE id = %s", (key,)).fetchone()
                self.assertEqual(count["count"], 0)
            count = connection.execute(
                "SELECT count(*) AS count FROM mutation_requests WHERE actor_id = %s AND operation = 'BENEFIT_UPDATE'",
                (self.worker,),
            ).fetchone()
            self.assertEqual(count["count"], 0)

    def connect(self):
        return psycopg.connect(self.db_url, autocommit=True, row_factory=dict_row, connect_timeout=5)

    def create_client_and_guidance(self):
        self.connection.execute(
            """
            INSERT INTO clients (
                id, organization_id, region_id, client_number, name, birth_date, source_label,
                calculation_status, calculation_run_id
            )
            VALUES (%s, %s, %s, %s, 'R08 롤백 검증 대상자', %s, '가상 자료', 'COMPLETE', %s)
            """,
            (self.client_id, self.org, self.dong, f"R08-{self.client_id}", self.today - timedelta(days=365 * 70), uuid4()),
        )
        self.connection.execute(
            """
            INSERT INTO client_assignments (id, client_id, worker_id, starts_at, reason)
            VALUES (%s, %s, %s, %s, 'R08 롤백 검증 배정')
            """,
            (uuid4(), self.client_id, self.worker, self.now - timedelta(days=1)),
        )
        self.connection.execute(
            """
            INSERT INTO benefits (id, name, type, source_system, external_id)
            VALUES (%s, 'R08 롤백 검증 혜택', 'CARE', 'DEMO', %s)
            """,
            (self.benefit_id, str(self.benefit_id)),
        )
        self.connection.execute(
            """
            INSERT INTO benefit_versions (
                id, benefit_id, rule_version, support_target, criteria_text, application_method,
                unverified_conditions, candidate_rules, source_url, reviewed_at, reviewed_by, effective_from
            )
            VALUES (%s, %s, 'R08-test', '테스트 대상', '테스트 기준', '테스트 신청 방법',
                    ARRAY['확인 필요 조건'],
                    '{"schema_version":1,"all":[{"field":"age","operator":"GTE","value":65,"source_clause":"검증용 연령 기준"}],"any":[]}',
                    'https://example.test/r08', %s, %s, %s)
            """,
            (self.rule_id, self.benefit_id, self.now - timedelta(days=1), self.worker, self.today - timedelta(days=1)),
        )

    def read_benefits(self):
        return list_client_benefits(self.connection, self.worker, self.client_id)

    def save(self, body, user=None, benefit_id=None):
        with self.connection.transaction():
            return record_client_benefit_action(
                self.connection, user or self.worker, self.client_id, benefit_id or self.benefit_id, body,
            )

    def expect_error(self, expected_code, body, user=None):
        with self.assertRaises(ApiError) as context:
            self.save(body, user=user)
        self.assertEqual(context.exception.code, expected_code)

    def check_actions(self):
        before = self.read_benefits()
        candidate = next(item for item in before.available_guidance if item.benefit_id == self.benefit_id)
        self.assertEqual(candidate.status, "INCOMPLETE")
        self.assertEqual(candidate.missing_conditions, ["확인 필요 조건"])
        self.assertIn("연령 기준", candidate.reason)
        self.assertIsNotNone(candidate.age)
        self.assertEqual(candidate.evaluated_on, self.today)
        self.assertIsNone(candidate.guidance.application_start_rule)
        self.assertNotIn("candidate_rules", candidate.guidance.model_dump())
        self.assertFalse(get_client(self.connection, self.worker, self.client_id).needs_benefit_review)
        self.expect_error("BENEFIT_STATE_CONFLICT", action_input("RESUMED", None))
        self.assertEqual(self.read_benefits().items, [])

        first = action_input("DISCOVERED", None, benefit_version_id=self.rule_id)
        self.expect_error("CLIENT_NOT_FOUND", first, user=self.other_worker)
        self.expect_error("BENEFIT_GUIDANCE_CONFLICT", action_input("GUIDED", None, benefit_version_id=uuid4()))
        discovered = self.save(first)
        self.client_benefit_id, self.action_id = discovered.client_benefit_id, discovered.action_record.action_id
        self.assertEqual(discovered.version, 1)
        self.assertEqual(discovered.support_status, "NEEDS_REVIEW")
        self.assertEqual(discovered.first_discovered_by, self.worker)
        self.assertTrue(get_client(self.connection, self.worker, self.client_id).needs_benefit_review)
        self.assertEqual(self.save(first), discovered)
        self.check_legacy_replay(first, discovered)
        self.assertEqual(discovered.screening.status, "INCOMPLETE")
        self.assertIsNotNone(discovered.screening.screened_at)
        screenings = self.saved_screenings()
        self.assertEqual(len(screenings), 1)
        self.screening_id = screenings[0]["id"]
        self.assertEqual(screenings[0]["input_snapshot"]["evaluation"], {
            "age": candidate.age, "evaluated_on": self.today.isoformat(),
        })
        self.expect_error("VERSION_CONFLICT", action_input("GUIDED", None))
        self.expect_error("REQUEST_KEY_CONFLICT", first.model_copy(update={"action": "GUIDED"}))

        applied = self.save(action_input("APPLIED", discovered.version))
        guided = self.save(action_input("GUIDED", applied.version))
        self.assertEqual(guided.support_status, "APPLIED")
        self.assertEqual(guided.receipt_status, "UNKNOWN")
        self.assertFalse(get_client(self.connection, self.worker, self.client_id).needs_benefit_review)
        self.assertEqual(len(self.saved_screenings()), 1)
        self.assertFalse(self.read_benefits().items[0].screening.stale)

        receipt = action_input(
            "RECEIPT_VERIFIED", guided.version, receipt_status="CONFIRMED", receipt_evidence="기관 확인 근거",
            receipt_verified_at=self.now,
        )
        confirmed = self.save(receipt)
        self.assertEqual(self.save(receipt), confirmed)
        self.assertEqual(confirmed.action_record.after_state.receipt_verified_by, self.worker)
        self.assertEqual(confirmed.action_record.benefit_version_id, self.rule_id)
        duplicate = self.save(receipt.model_copy(update={"request_key": str(uuid4()), "expected_version": confirmed.version}))
        self.check_client_input(2)
        self.assertEqual(len(self.saved_screenings()), 2)
        rechecked = self.save(receipt.model_copy(update={
            "request_key": str(uuid4()), "expected_version": duplicate.version, "receipt_evidence": "기관 재확인 근거",
        }))
        self.assertEqual(rechecked.receipt_status, "CONFIRMED")
        data = self.read_benefits()
        actions = {record.action_id: record for record in data.items[0].action_history}
        self.assertEqual(len(actions), 6)
        self.assertEqual(actions[self.action_id].action, "DISCOVERED")
        self.assertIsNone(actions[self.action_id].before_state.first_discovered_by)
        self.assertEqual(actions[self.action_id].after_state.first_discovered_by, self.worker)
        self.assertFalse(data.items[0].screening.stale)
        self.assertIsNone(data.items[0].current_screening)
        self.assertNotIn(self.benefit_id, [item.benefit_id for item in data.available_guidance])
        snapshots = self.saved_screenings()
        self.assertEqual([row["input_version"] for row in snapshots], [1, 2, 3])
        self.assertEqual(snapshots[0]["input_snapshot"]["receipts"], [])
        self.assertEqual(snapshots[1]["input_snapshot"]["receipts"][0]["receipt_evidence"], "기관 확인 근거")
        self.assertEqual(snapshots[2]["input_snapshot"]["receipts"][0]["receipt_evidence"], "기관 재확인 근거")
        self.check_client_input(3)
        with self.connection.transaction(force_rollback=True):
            self.connection.execute("UPDATE clients SET input_version = 4 WHERE id = %s", (self.client_id,))
            item = self.read_benefits().items[0]
            self.assertTrue(item.screening.stale)
            self.assertIsNone(item.current_screening.screened_at)
            self.assertFalse(item.current_screening.stale)
            self.assertEqual(len(self.saved_screenings()), 3)

    def check_legacy_replay(self, request, recorded):
        original = recorded.model_dump(mode="json")
        original.pop("precheck_status")
        for key in ("application_timing", "income_standard_year", "income_check_status"):
            original["screening"].pop(key)
        with self.connection.transaction(force_rollback=True):
            self.connection.execute(
                """
                UPDATE mutation_requests SET result_payload = jsonb_set(result_payload, '{response}', %s)
                WHERE actor_id = %s AND operation = 'BENEFIT_UPDATE' AND request_key = %s
                """,
                (Jsonb(original), self.worker, request.request_key),
            )
            overrides = app.dependency_overrides.copy()
            app.dependency_overrides[get_write_connection] = lambda: self.connection
            app.dependency_overrides[get_current_writer_id] = lambda: self.worker
            try:
                data = self.request(
                    "POST", f"/clients/{self.client_id}/benefits/{self.benefit_id}/actions",
                    payload=request.model_dump(mode="json"),
                )
                self.assertEqual(data, original)
            finally:
                app.dependency_overrides.clear()
                app.dependency_overrides.update(overrides)

    def saved_screenings(self):
        return self.connection.execute(
            """
            SELECT id, input_version, input_snapshot FROM benefit_screenings
            WHERE client_benefit_id = %s ORDER BY input_version
            """,
            (self.client_benefit_id,),
        ).fetchall()

    def check_receipt_correction(self):
        pension, pension_rule, care_rule = [uuid4() for _ in range(3)]
        condition = "테스트 수급 유형 확인"
        care_rules = {**RULES, "schema_version": 2, "receipt_evidence": {
            "source_system": "DEMO", "benefit_external_id": str(pension), "condition": condition,
        }}
        self.connection.execute(
            "INSERT INTO benefits (id, name, type, source_system, external_id) VALUES (%s, '테스트 기초연금', 'CASH', 'DEMO', %s)",
            (pension, str(pension)),
        )
        self.connection.execute("UPDATE benefit_versions SET effective_to = %s WHERE id = %s", (self.today, self.rule_id))
        local_pension_rules = {**PENSION_RULES, "income_threshold": {**PENSION_RULES["income_threshold"], "year": self.today.year}}
        for benefit, version, name, rules, conditions in (
            (pension, pension_rule, "PENSION-test", local_pension_rules, []),
            (self.benefit_id, care_rule, "CARE-test", care_rules, [condition, "별도 돌봄 선정"]),
        ):
            self.connection.execute(
                """
                INSERT INTO benefit_versions (
                    id, benefit_id, rule_version, support_target, criteria_text, application_method,
                    unverified_conditions, candidate_rules, source_url, reviewed_at, reviewed_by, effective_from
                )
                VALUES (%s, %s, %s, '테스트 대상', '테스트 기준', '테스트 신청', %s, %s,
                        'https://example.test/r08', %s, %s, %s)
                """,
                (version, benefit, name, conditions, Jsonb(rules), self.now, self.worker, self.today),
            )

        def care_item():
            return next(item for item in self.read_benefits().items if item.benefit_id == self.benefit_id)

        self.assertIn(condition, care_item().current_screening.missing_conditions)
        pension_receipt = self.save(action_input(
            "RECEIPT_VERIFIED", None, receipt_status="CONFIRMED", receipt_evidence="테스트 기관 확인",
            receipt_verified_at=self.now,
        ), benefit_id=pension)
        self.assertEqual(pension_receipt.precheck_status, "RECEIVING")
        self.assertEqual(care_item().current_screening.missing_conditions, ["별도 돌봄 선정"])
        care_action = self.save(action_input("GUIDED", care_item().version))
        self.assertEqual(care_action.receipt_status, "CONFIRMED")
        self.assertEqual(self.saved_screenings()[-1]["input_snapshot"]["receipts"][0]["benefit_id"], str(pension))
        evidence = {"receipt_status": "NOT_RECEIVING", "receipt_evidence": "테스트 기관 정정 확인", "receipt_verified_at": self.now}
        with self.assertRaises(ApiError) as rejected:
            self.save(action_input("RECEIPT_VERIFIED", pension_receipt.version, **evidence), benefit_id=pension)
        self.assertEqual(rejected.exception.code, "BENEFIT_RECEIPT_CORRECTION_REQUIRED")
        self.assertFalse(care_item().screening.stale)
        correction = action_input("RECEIPT_CORRECTED", pension_receipt.version, reason="테스트 확인 정정", **evidence)
        corrected = self.save(correction, benefit_id=pension)
        self.assertEqual(self.save(correction, benefit_id=pension), corrected)
        self.assertEqual(corrected.action_record.before_state.receipt_status, "CONFIRMED")
        self.assertEqual(corrected.action_record.after_state.receipt_status, "NOT_RECEIVING")
        self.assertEqual(corrected.action_record.reason, correction.reason)
        self.assertEqual(care_item().receipt_status, "CONFIRMED")
        self.assertTrue(care_item().screening.stale)
        self.assertIn(condition, care_item().current_screening.missing_conditions)
        self.assertEqual(len(self.saved_screenings()), 4)
        self.check_public_reads_and_income(pension, corrected)

    def check_public_reads_and_income(self, pension, corrected):
        overrides = app.dependency_overrides.copy()
        app.dependency_overrides[get_connection] = lambda: self.connection
        app.dependency_overrides[get_current_user_id] = lambda: self.worker
        try:
            history = self.request("GET", f"/clients/{self.client_id}/history", params={"event_type": "BENEFIT"})
            event = next(item for item in history["items"] if item["event_id"] == str(corrected.action_record.action_id))
            self.assertEqual(event["detail"]["action"], "RECEIPT_CORRECTED")
            self.assertIn("수급 정정", event["summary"])

            for revision, spouse, income, checked_year, expected in (
                (1, "SINGLE", 2470000, self.today.year, "MET"),
                (2, "COUPLE", 3952001, self.today.year, "NOT_MET"),
                (3, "COUPLE", 0, self.today.year - 1, "NEEDS_CONFIRMATION"),
            ):
                with self.subTest(revision=revision):
                    fact = pension_evidence(spouse, income, year=checked_year, checked_at=self.now.isoformat())
                    self.connection.execute(
                        "INSERT INTO client_profiles (id, client_id, revision, field_evidence) VALUES (%s, %s, %s, %s)",
                        (uuid4(), self.client_id, revision, Jsonb({"basic_pension": fact})),
                    )
                    data = self.request("GET", f"/clients/{self.client_id}/benefits")
                    item = next(benefit for benefit in data["items"] if benefit["benefit_id"] == str(pension))
                    current = item["current_screening"] or item["screening"]
                    self.assertEqual(current["income_check_status"], expected)
                    self.assertNotIn("income_evidence", current)
                    if revision == 1:
                        guided = self.save(action_input("GUIDED", corrected.version), benefit_id=pension)
                        snapshot = self.connection.execute(
                            "SELECT input_snapshot FROM benefit_screenings WHERE client_benefit_id = %s "
                            "AND input_snapshot ? 'verified_income_evidence'",
                            (guided.client_benefit_id,),
                        ).fetchone()["input_snapshot"]
                        stored = snapshot["verified_income_evidence"]["recognized_income_krw"]
                        self.assertEqual(stored["value"], 2470000)
                        self.assertEqual(stored["source_label"], "테스트 기관")
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(overrides)

    def check_client_input(self, generation):
        client = self.connection.execute(
            "SELECT version, input_version, calculation_status, calculation_run_id FROM clients WHERE id = %s",
            (self.client_id,),
        ).fetchone()
        self.assertEqual(client, {
            "version": 1, "input_version": generation, "calculation_status": "PENDING", "calculation_run_id": None,
        })
