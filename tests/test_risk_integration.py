"""R06 통합 검증. R06_ROLLBACK_TEST=1을 설정한 changwon_dev에서 실행합니다."""

import os
import unittest
from datetime import date, timedelta
from unittest.mock import patch
from uuid import uuid4

from psycopg.types.json import Jsonb

from config.database import get_connection, get_write_connection
from config.settings import get_settings
from main import app
from tests import test_plans, test_risk_calculator


@unittest.skipUnless(os.getenv("R06_ROLLBACK_TEST") == "1", "R06 롤백 통합 검증은 명시적으로 실행합니다.")
class RiskDatabaseTests(unittest.TestCase):
    def test_risk_read_recalculate_and_saved_contact_refresh(self):
        settings = get_settings()
        self.assertTrue(settings.database_url, "기존 API의 DATABASE_URL이 필요합니다.")
        self.client_id, self.model_id, self.checklist_id = (uuid4() for _ in range(3))
        self.model_version = f"R06-{self.model_id}"
        self.fixture = test_plans.PlanDatabaseTests()
        self.fixture.org, self.fixture.district, self.fixture.dong, self.fixture.worker, self.fixture.other_worker = (
            uuid4() for _ in range(5)
        )
        with self.fixture.connect() as connection:
            self.assertEqual(connection.execute("SELECT current_database() AS name").fetchone()["name"], "changwon_dev")
            self.fixture.connection = connection
            self.addCleanup(self.verify_rollback)
            with connection.transaction(force_rollback=True):
                connection.execute("SET LOCAL lock_timeout = '2s'")
                connection.execute("SET LOCAL statement_timeout = '5s'")
                self.fixture.now = connection.execute("SELECT transaction_timestamp() AS now").fetchone()["now"]
                self.fixture.today = self.fixture.now.astimezone(test_plans.SEOUL).date()
                self.fixture.create_scope()
                self.create_fixtures(connection)

                auth_settings = settings.model_copy(update={
                    "dev_user_id": self.fixture.worker, "contact_write_dev_user_id": None,
                })
                with (
                    patch("util.authentication.get_settings", return_value=auth_settings),
                    patch("handler.contact_handler.get_write_connection", self.fixture.reuse_connection),
                    patch.dict(app.dependency_overrides, {
                        get_connection: self.fixture.reuse_connection,
                        get_write_connection: self.fixture.reuse_connection,
                    }),
                ):
                    self.check_flow(connection, auth_settings)

    def create_fixtures(self, connection):
        fixture = self.fixture
        connection.execute(
            """
            INSERT INTO clients (id, organization_id, region_id, client_number, name, source_label,
                                 birth_date, latitude, longitude)
            VALUES (%s, %s, %s, %s, 'R06 롤백 검증 대상자', '가상 자료', %s, 35.0, 128.0)
            """,
            (self.client_id, fixture.org, fixture.dong, f"R06-{self.client_id}", date(fixture.today.year - 80, 1, 1)),
        )
        connection.execute(
            """
            INSERT INTO client_assignments (id, client_id, worker_id, starts_at, reason)
            VALUES (%s, %s, %s, %s, 'R06 롤백 검증 배정')
            """,
            (uuid4(), self.client_id, fixture.worker, fixture.now - timedelta(days=3)),
        )
        values = {
            "income_band": "GENERAL", "household_type": "WITH_FAMILY",
            "fall_history": False, "mobility": "INDEPENDENT", "health_flags": [],
        }
        evidence = {
            field: {"status": "KNOWN", "source_label": "가상 자료", "checked_at": fixture.now.isoformat()}
            for field in values
        }
        connection.execute(
            """
            INSERT INTO client_profiles (
                id, client_id, revision, household_type, income_band, fall_history, mobility, health_flags, field_evidence
            ) VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s)
            """,
            (uuid4(), self.client_id, values["household_type"], values["income_band"], values["fall_history"],
             values["mobility"], values["health_flags"], Jsonb(evidence)),
        )
        connection.execute(
            """
            INSERT INTO risk_models (
                id, version_code, status, normalization_rules, grade_boundaries, recommended_intervals, published_at
            ) VALUES (%s, %s, 'PUBLISHED', %s, %s, '[{"condition":"NEXT_CHECK_DATE","days":null}]'::jsonb, %s)
            """,
            (self.model_id, self.model_version, Jsonb(test_risk_calculator.RULES),
             Jsonb(test_risk_calculator.GRADE_BOUNDARIES), fixture.now),
        )
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO risk_model_factors (id, risk_model_id, factor_code, weight, sort_order)
                VALUES (%s, %s, %s, %s, %s)
                """,
                [(uuid4(), self.model_id, code, weight, order)
                 for order, (code, weight) in enumerate(test_risk_calculator.WEIGHTS.items(), 1)],
            )
        connection.execute(
            """
            INSERT INTO checklist_versions (id, version_code, name, effective_from, published_at)
            VALUES (%s, %s, 'R06 롤백 검증 양식', %s, %s)
            """,
            (self.checklist_id, f"R06-{self.checklist_id}", fixture.now, fixture.now),
        )

    def check_flow(self, connection, auth_settings):
        fixture = self.fixture
        client_path = f"/clients/{self.client_id}"
        risk_path = f"{client_path}/risk"
        recalculate_path = f"{risk_path}/recalculate"
        before = fixture.request("GET", risk_path)
        self.assertEqual(before["current_model_version"], self.model_version)
        self.assertEqual(before["calculation_status"], "PENDING")
        self.assertIsNone(before["snapshot"])
        self.assertEqual(fixture.request("POST", recalculate_path, expected=401)["code"], "AUTH_REQUIRED")
        auth_settings.contact_write_dev_user_id = fixture.worker

        initial = fixture.request("POST", recalculate_path)
        first = self.assert_current_incomplete(initial, version=1)
        self.assertEqual(fixture.request("GET", risk_path), initial)
        summary = fixture.request("GET", client_path)["risk"]
        self.assertEqual((summary["calculation_status"], summary["completeness"], summary["stale"]),
                         ("INCOMPLETE", "INCOMPLETE", False))
        self.assertIsNone(summary["score"])
        self.assertIsNone(summary["grade"])

        connection.execute(
            """
            UPDATE clients SET input_version = input_version + 1, calculation_status = 'PENDING',
                calculation_run_id = NULL, calculation_started_at = NULL, calculation_finished_at = NULL
            WHERE id = %s
            """,
            (self.client_id,),
        )
        stale = fixture.request("GET", risk_path)
        self.assertEqual(stale["calculation_status"], "PENDING")
        self.assertEqual(stale["snapshot"], first | {"stale": True})
        self.assertTrue(fixture.request("GET", client_path)["risk"]["stale"])

        second = self.assert_current_incomplete(fixture.request("POST", recalculate_path), version=2)
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(second["factors"][-1]["normalized_value"], 100)

        form = fixture.request("GET", f"{client_path}/contact-form")
        occurred_at = fixture.now - timedelta(seconds=1)
        self.request_key = str(uuid4())
        payload = {
            "request_key": self.request_key,
            "expected_version": form["client_version"],
            "checklist_version_id": form["checklist_version_id"],
            "answers": [],
            "channel": "PHONE",
            "occurred_at": occurred_at.isoformat(),
            "result": "SUCCESS",
            "next_check_date": fixture.today.isoformat(),
        }
        self.assertEqual(form["checklist_version_id"], str(self.checklist_id))
        saved = fixture.request("POST", f"{client_path}/contacts", payload=payload, expected=201)
        self.assertEqual(saved["calculation_status"], "PENDING")
        third = self.assert_current_incomplete(fixture.request("GET", risk_path), version=3)
        self.assertEqual(third["factors"][-1]["normalized_value"], 0)
        self.assertEqual(fixture.request("POST", f"{client_path}/contacts", payload=payload, expected=201), saved)
        self.assertEqual(fixture.request("GET", risk_path)["snapshot"]["snapshot_id"], third["snapshot_id"])
        count = connection.execute(
            "SELECT count(*) AS total FROM risk_snapshots WHERE client_id = %s", (self.client_id,),
        ).fetchone()["total"]
        self.assertEqual(count, 3)

        next_contact = payload | {
            "request_key": str(uuid4()),
            "expected_version": saved["client_version"],
            "occurred_at": fixture.now.isoformat(),
        }
        self.check_contact_survives_risk_failure(client_path, next_contact, third)

    def check_contact_survives_risk_failure(self, client_path, payload, previous_snapshot):
        response_statuses = []
        statuses_at_calculation = []

        async def observe_response(scope, receive, send):
            async def observe_message(message):
                if message["type"] == "http.response.start":
                    response_statuses.append(message["status"])
                await send(message)

            await app(scope, receive, observe_message)

        def fail_calculation(*args, **kwargs):
            statuses_at_calculation.append(response_statuses.copy())
            raise RuntimeError("시험용 계산 오류")

        with (
            patch.object(test_plans, "app", observe_response),
            patch("service.risk_calculation_service.calculate_risk", side_effect=fail_calculation),
            self.assertLogs("service.risk_calculation_service", level="ERROR"),
        ):
            saved = self.fixture.request("POST", f"{client_path}/contacts", payload=payload, expected=201)
        self.assertEqual(statuses_at_calculation, [[201]])
        self.assertEqual(saved["calculation_status"], "PENDING")

        history = self.fixture.request("GET", f"{client_path}/history", params={"event_type": "CONTACT"})
        self.assertEqual(history["total"], 2)
        event = next(item for item in history["items"] if item["event_id"] == saved["contact_id"])
        self.assertEqual(event["detail"]["result"], "SUCCESS")
        self.assertEqual(event["detail"]["next_check_date"], payload["next_check_date"])

        failed = self.fixture.request("GET", f"{client_path}/risk")
        self.assertEqual(failed["calculation_status"], "FAILED")
        self.assertEqual(failed["calculation_error_code"], "RISK_CALCULATION_FAILED")
        self.assertEqual(failed["input_version"], previous_snapshot["input_version"] + 1)
        self.assertEqual(failed["snapshot"], previous_snapshot | {"stale": True})

    def assert_current_incomplete(self, data, *, version):
        self.assertEqual(data["calculation_status"], "INCOMPLETE")
        self.assertEqual(data["input_version"], version)
        snapshot = data["snapshot"]
        self.assertEqual(snapshot["model_version"], self.model_version)
        self.assertEqual(snapshot["input_version"], version)
        self.assertEqual(snapshot["completeness"], "INCOMPLETE")
        self.assertFalse(snapshot["stale"])
        self.assertIsNone(snapshot["score"])
        self.assertIsNone(snapshot["grade"])
        self.assertEqual(snapshot["missing_factors"], ["ENVIRONMENT", "WEATHER"])
        self.assertEqual([factor["factor_code"] for factor in snapshot["factors"]], list(test_risk_calculator.WEIGHTS))
        health = snapshot["factors"][2]
        self.assertEqual(health["normalized_value"], 0)
        self.assertIs(health["raw_input"]["values"]["fall_history"], False)
        self.assertEqual(health["raw_input"]["values"]["health_flags"], [])
        for factor in snapshot["factors"][3:5]:
            self.assertEqual(factor["input_status"], "UNAVAILABLE")
            self.assertIsNone(factor["contribution"])
            self.assertTrue(factor["missing_reason"])
        return snapshot

    def verify_rollback(self):
        with self.fixture.connect() as connection:
            remaining = connection.execute(
                """
                SELECT EXISTS (SELECT 1 FROM clients WHERE id = %(client)s)
                    OR EXISTS (SELECT 1 FROM contact_records WHERE client_id = %(client)s)
                    OR EXISTS (SELECT 1 FROM risk_snapshots WHERE client_id = %(client)s)
                    OR EXISTS (SELECT 1 FROM risk_models WHERE id = %(model)s)
                    OR EXISTS (SELECT 1 FROM checklist_versions WHERE id = %(checklist)s)
                    OR EXISTS (SELECT 1 FROM mutation_requests WHERE actor_id = %(worker)s) AS exists
                """,
                {"client": self.client_id, "model": self.model_id, "checklist": self.checklist_id,
                 "worker": self.fixture.worker},
            ).fetchone()["exists"]
            self.assertFalse(remaining, "롤백 검증 데이터가 남았습니다.")
