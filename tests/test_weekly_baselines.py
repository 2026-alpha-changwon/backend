"""R11 주초 명단 선정과 R11_ROLLBACK_TEST=1 통합 검증입니다."""

import json
import os
import unittest
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from psycopg.types.json import Jsonb

from config.settings import get_settings
from data.risk_sources import capture_risk_cache_files
from service import weekly_baseline_service as baselines
from tests import test_plans, test_risk_calculator


PROFILE = {
    "income_band": "GENERAL", "household_type": "WITH_FAMILY", "fall_history": False,
    "mobility": "INDEPENDENT", "health_flags": [],
}
RULES = test_risk_calculator.RULES | {
    "CONTACT_GAP": test_risk_calculator.rule(
        "ELAPSED_DAY_BANDS", bands=[{"min": 0, "score": 0}], no_success_score=0,
    ),
}


def profile_evidence(checked_at):
    return {
        field: {"status": "KNOWN", "source_label": "가상 자료", "checked_at": checked_at.isoformat()}
        for field in PROFILE
    }


def write_risk_cache(cache_dir, region_id, baseline, *, weather_fetched_at=None, weather_valid_to=None):
    reference_at = baseline - timedelta(minutes=2)
    weather_fetched_at = weather_fetched_at or reference_at
    weather_valid_to = weather_valid_to or baseline + timedelta(minutes=8)
    metadata = {
        "schema_version": 1, "dataset_version": "test-1", "fetch_status": "SUCCESS", "error_code": None,
        "fetched_at": reference_at.isoformat(), "last_success_at": reference_at.isoformat(),
        "reference_date": reference_at.date().isoformat(), "source_url": "https://example.test/weekly-baseline",
    }
    datasets = {
        "elderly_pedestrian_accident_hotspots.json": {
            **metadata, "source_id": "test-environment",
            "coverage": {"complete": True, "bbox": [127, 34, 129, 36], "reference_year": reference_at.year},
            "records": [],
        },
        "weather_areas.json": {
            **metadata, "source_id": "test-weather-areas",
            "coverage": {"complete": True, "region_ids": [str(region_id)]},
            "records": [{
                "region_id": str(region_id), "area_code": "test-area", "mapping_source": "가상 자료",
                "valid_from": reference_at.date().isoformat(), "valid_to": None,
            }],
        },
        "weather_alerts.json": {
            **metadata, "source_id": "test-weather-alerts", "fetched_at": weather_fetched_at.isoformat(),
            "last_success_at": weather_fetched_at.isoformat(),
            "coverage": {
                "complete": True, "area_codes": ["test-area"], "alert_types": ["HEAT", "COLD"],
                "valid_from": reference_at.isoformat(), "valid_to": weather_valid_to.isoformat(),
            },
            "records": [],
        },
    }
    for filename, value in datasets.items():
        (cache_dir / filename).write_text(json.dumps(value), encoding="utf-8")


class BaselinePolicyTests(unittest.TestCase):
    def test_cache_written_after_cutoff_is_excluded_even_if_source_time_is_older(self):
        baseline = datetime.now(timezone.utc) - timedelta(seconds=1)
        with TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            write_risk_cache(cache_dir, uuid4(), baseline)
            cache = capture_risk_cache_files(cache_dir, baseline)
            self.assertTrue(all(value is None for value in cache.values()))
            later_cache = capture_risk_cache_files(cache_dir, datetime.now(timezone.utc) + timedelta(seconds=1))
            self.assertTrue(all(value["cache_available_at"] for value in later_cache.values()))

    def test_capture_only_during_first_minute_of_korean_monday(self):
        monday = datetime(2026, 12, 13, 15, tzinfo=timezone.utc)
        for instant in (monday - timedelta(microseconds=1), monday + timedelta(minutes=1), monday + timedelta(days=1)):
            with self.subTest(instant=instant):
                connection = MagicMock()
                result = baselines.capture_weekly_baselines(connection, captured_at=instant)
                self.assertEqual(result.status, "OUTSIDE_CAPTURE_WINDOW")
                connection.execute.assert_not_called()

        for instant in (monday, monday + timedelta(seconds=59)):
            with self.subTest(instant=instant):
                connection = MagicMock()
                connection.execute.return_value.fetchall.return_value = []
                result = baselines.capture_weekly_baselines(connection, captured_at=instant)
                self.assertEqual(result.status, "CAPTURED")
                params = connection.execute.call_args.args[1]
                self.assertEqual(params["baseline"].isoformat(), "2026-12-14T00:00:00+09:00")
                self.assertEqual(params["period_end"].isoformat(), "2026-12-21T00:00:00+09:00")

    def test_sources_fetched_after_midnight_and_expired_sources_are_distinct(self):
        baseline = datetime(2026, 12, 14, tzinfo=baselines.SEOUL)
        region_id = uuid4()
        row = {
            "client_id": uuid4(), "assignment_id": uuid4(), "region_id": region_id, "source_label": "가상 자료",
            "birth_date": baseline.date().replace(year=baseline.year - 80),
            "basic_info_checked_at": baseline - timedelta(days=1), "last_success_at": None,
            "latitude": 35.0, "longitude": 128.0,
            "profile": PROFILE | {"field_evidence": profile_evidence(baseline - timedelta(days=1))},
        }
        model = {
            "normalization_rules": RULES, "grade_boundaries": test_risk_calculator.GRADE_BOUNDARIES,
            "model_factors": [{"code": code, "weight": str(weight)} for code, weight in test_risk_calculator.WEIGHTS.items()],
        }
        with TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            settings = SimpleNamespace(cache_dir=cache_dir)
            with (
                patch("service.risk_inputs.get_settings", return_value=settings),
                patch("service.weekly_baseline_service.get_settings", return_value=settings),
            ):
                cases = (
                    ({}, Decimal(8), None),
                    ({"weather_fetched_at": baseline + timedelta(seconds=1)}, None, "NOT_CALCULATED"),
                    ({"weather_valid_to": baseline}, None, "EXPIRED"),
                )
                for cache_options, score, exclusion in cases:
                    with self.subTest(cache_options=cache_options):
                        write_risk_cache(cache_dir, region_id, baseline, **cache_options)
                        [candidate], _ = baselines._assess_roster([row], model, baseline, {})
                        self.assertEqual((candidate.score, candidate.exclusion_reason), (score, exclusion))


class ScopedConnection:
    def __init__(self, connection, worker_id):
        self.connection = connection
        self.worker_id = worker_id

    def execute(self, query, params=None):
        if query == baselines._WORKERS_SQL:
            query = f"SELECT * FROM ({query}) test_workers WHERE test_workers.worker_id = %(test_worker_id)s"
            params = params | {"test_worker_id": self.worker_id}
        return self.connection.execute(query, params)

    def cursor(self):
        return self.connection.cursor()


@unittest.skipUnless(os.getenv("R11_ROLLBACK_TEST") == "1", "R11 롤백 통합 검증은 명시적으로 실행합니다.")
class BaselineCaptureDatabaseTests(unittest.TestCase):
    def test_saves_eight_valid_ranks_two_selected_and_ignores_retries(self):
        settings = get_settings()
        self.assertTrue(settings.database_url, "기존 API의 DATABASE_URL이 필요합니다.")
        fixture = test_plans.PlanDatabaseTests()
        fixture.org, fixture.district, fixture.dong, fixture.worker, fixture.other_worker = [uuid4() for _ in range(5)]
        self.fixture = fixture
        self.model_id, self.checklist_id = uuid4(), uuid4()
        self.valid_clients = sorted(uuid4() for _ in range(8))
        self.unscored_client = uuid4()
        with fixture.connect() as connection:
            self.assertEqual(connection.execute("SELECT current_database() AS name").fetchone()["name"], "changwon_dev")
            with connection.transaction(force_rollback=True), TemporaryDirectory() as directory:
                fixture.connection = connection
                connection.execute("SET LOCAL lock_timeout = '2s'")
                connection.execute("SET LOCAL statement_timeout = '5s'")
                today = connection.execute("SELECT (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date AS today").fetchone()["today"]
                fixture.today = today + timedelta(days=7 - today.weekday())
                self.start = datetime.combine(fixture.today, time.min, tzinfo=baselines.SEOUL)
                self.backdated = self.start - timedelta(days=10)
                self.create_historical_scope()
                self.create_model_and_checklist()
                self.create_members()
                self.create_ended_assignment()
                cache_dir = Path(directory)
                write_risk_cache(cache_dir, fixture.dong, self.start)
                test_settings = settings.model_copy(update={"cache_dir": cache_dir})
                with (
                    patch("service.risk_inputs.get_settings", return_value=test_settings),
                    patch("service.weekly_baseline_service.get_settings", return_value=test_settings),
                ):
                    self.check_capture(connection)
            remaining = connection.execute(
                "SELECT count(*) AS total FROM weekly_snapshots WHERE worker_id = %s", (fixture.worker,),
            ).fetchone()["total"]
            self.assertEqual(remaining, 0)

    def create_historical_scope(self):
        fixture = self.fixture
        connection = fixture.connection
        fixture.create_scope()
        for table, ids in (
            ("organizations", [fixture.org]), ("regions", [fixture.district, fixture.dong]),
            ("users", [fixture.worker, fixture.other_worker]),
        ):
            connection.execute(
                f"UPDATE {table} SET created_at = %s, updated_at = %s WHERE id = ANY(%s)",
                (self.backdated, self.backdated, ids),
            )
        connection.execute("UPDATE organization_regions SET created_at = %s WHERE organization_id = %s",
                           (self.backdated, fixture.org))
        connection.execute("UPDATE user_regions SET created_at = %s WHERE user_id = %s", (self.backdated, fixture.worker))

    def create_model_and_checklist(self):
        connection = self.fixture.connection
        published_at = self.start - timedelta(seconds=1)
        connection.execute(
            """
            INSERT INTO risk_models (id, created_at, version_code, status, normalization_rules, grade_boundaries,
                                     recommended_intervals, published_at)
            VALUES (%s, %s, %s, 'PUBLISHED', %s, %s, '[{"condition":"NEXT_CHECK_DATE","days":null}]', %s)
            """,
            (self.model_id, published_at, f"R11-{self.model_id}", Jsonb(RULES),
             Jsonb(test_risk_calculator.GRADE_BOUNDARIES), published_at),
        )
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO risk_model_factors (id, created_at, risk_model_id, factor_code, weight, sort_order)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                [(uuid4(), published_at, self.model_id, code, weight, order)
                 for order, (code, weight) in enumerate(test_risk_calculator.WEIGHTS.items(), 1)],
            )
        connection.execute(
            """
            INSERT INTO checklist_versions (id, version_code, name, effective_from, published_at)
            VALUES (%s, %s, 'R11 주초 검증 양식', %s, %s)
            """,
            (self.checklist_id, f"R11-{self.checklist_id}", self.backdated, self.backdated),
        )

    def create_members(self):
        fixture = self.fixture
        connection = fixture.connection
        birth_date = self.start.date().replace(year=self.start.year - 80)
        oldest_korean_date = self.start - timedelta(days=4)
        contact_times = [oldest_korean_date + timedelta(hours=10), oldest_korean_date + timedelta(hours=1)]
        contact_times += [self.start - timedelta(days=2)] * 6
        for index, client_id in enumerate([*self.valid_clients, self.unscored_client]):
            assignment_id = uuid4()
            connection.execute(
                """
                INSERT INTO clients (id, created_at, updated_at, organization_id, region_id, client_number,
                                     name, source_label, birth_date, basic_info_checked_at, latitude, longitude)
                VALUES (%s, %s, %s, %s, %s, %s, 'R11 주초 검증 대상자', '가상 자료', %s, %s, 35.0, 128.0)
                """,
                (client_id, self.backdated, self.backdated, fixture.org, fixture.dong, f"R11-{client_id}",
                 birth_date, self.backdated),
            )
            connection.execute(
                """
                INSERT INTO client_assignments (id, created_at, updated_at, client_id, worker_id, starts_at, reason)
                VALUES (%s, %s, %s, %s, %s, %s, 'R11 주초 검증 배정')
                """,
                (assignment_id, self.backdated, self.backdated, client_id, fixture.worker, self.backdated),
            )
            if client_id == self.unscored_client:
                continue
            connection.execute(
                """
                INSERT INTO client_profiles (id, client_id, created_at, revision, household_type, income_band,
                                             fall_history, mobility, health_flags, field_evidence)
                VALUES (%s, %s, %s, 1, %s, %s, %s, %s, %s, %s)
                """,
                (uuid4(), client_id, self.backdated, PROFILE["household_type"], PROFILE["income_band"],
                 PROFILE["fall_history"], PROFILE["mobility"], PROFILE["health_flags"],
                 Jsonb(profile_evidence(self.backdated))),
            )
            occurred_at = contact_times[index]
            registered_at = self.start + timedelta(seconds=1) if index == 7 else occurred_at
            self.create_contact(client_id, assignment_id, occurred_at, registered_at)

    def create_contact(self, client_id, assignment_id, occurred_at, registered_at):
        fixture = self.fixture
        request_id = uuid4()
        fixture.connection.execute(
            """
            INSERT INTO mutation_requests (id, actor_id, operation, request_key, request_payload, result_payload, completed_at)
            VALUES (%s, %s, 'CONTACT_CREATE', %s, '{}'::jsonb, '{}'::jsonb, clock_timestamp())
            """,
            (request_id, fixture.worker, str(request_id)),
        )
        fixture.connection.execute(
            """
            INSERT INTO contact_records (id, created_at, client_id, worker_id, assignment_id, organization_id, region_id,
                                         checklist_version_id, channel, result, occurred_at, next_check_date, mutation_request_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'PHONE', 'SUCCESS', %s, %s, %s)
            """,
            (uuid4(), registered_at, client_id, fixture.worker, assignment_id, fixture.org, fixture.dong,
             self.checklist_id, occurred_at, occurred_at.date(), request_id),
        )

    def create_ended_assignment(self):
        fixture = self.fixture
        client_id = uuid4()
        fixture.connection.execute(
            """
            INSERT INTO clients (id, created_at, updated_at, organization_id, region_id, client_number, name, source_label)
            VALUES (%s, %s, %s, %s, %s, %s, '주초 이전 인계 대상자', '가상 자료')
            """,
            (client_id, self.backdated, self.start + timedelta(seconds=1), fixture.org, fixture.dong, f"R11-{client_id}"),
        )
        fixture.connection.execute(
            """
            INSERT INTO client_assignments (id, created_at, updated_at, client_id, worker_id, starts_at, ends_at, reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s, '주초 이전에 종료된 배정')
            """,
            (uuid4(), self.backdated, self.backdated, client_id, fixture.worker, self.backdated,
             self.start - timedelta(days=1)),
        )

    def check_capture(self, connection):
        worker_id = self.fixture.worker
        scoped = ScopedConnection(connection, worker_id)
        past = baselines.capture_weekly_baselines(scoped, captured_at=self.start + timedelta(days=1))
        self.assertEqual(past.status, "OUTSIDE_CAPTURE_WINDOW")
        captured_at = self.start + timedelta(seconds=10)
        captured = baselines.capture_weekly_baselines(scoped, captured_at=captured_at)
        self.assertEqual((captured.status, captured.created_count, captured.uncertain_count), ("CAPTURED", 1, 0))
        repeated = baselines.capture_weekly_baselines(scoped, captured_at=captured_at)
        self.assertEqual((repeated.status, repeated.created_count), ("CAPTURED", 0))

        [snapshot] = connection.execute("SELECT * FROM weekly_snapshots WHERE worker_id = %s", (worker_id,)).fetchall()
        self.assertEqual((snapshot["period_start"], snapshot["period_end"], snapshot["baseline_at"]),
                         (self.start, self.start + timedelta(days=7), self.start))
        self.assertEqual(snapshot["policy_snapshot"]["risk_model_id"], str(self.model_id))
        rows = connection.execute(
            """
            SELECT client_id, score, rank, selected_top20, exclusion_reason
            FROM weekly_members WHERE weekly_snapshot_id = %s ORDER BY rank NULLS LAST
            """,
            (snapshot["id"],),
        ).fetchall()
        self.assertEqual([row["client_id"] for row in rows],
                         [self.valid_clients[7], *self.valid_clients[:7], self.unscored_client])
        self.assertEqual([row["rank"] for row in rows], [*range(1, 9), None])
        self.assertEqual({row["score"] for row in rows[:8]}, {Decimal(8)})
        self.assertEqual([row["selected_top20"] for row in rows], [True, True] + [False] * 7)
        self.assertEqual(rows[-1]["exclusion_reason"], "NOT_CALCULATED")
