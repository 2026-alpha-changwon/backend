"""계산 결과 재사용과 조회의 오래된 점수 표시에 같은 기준이 적용되는지 검증합니다."""

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from data.risk_weather import refresh_weather
from service.client_service import risk_snapshot_is_stale
from service.risk_inputs import can_reuse_result, external_sources


class RiskFreshnessTests(unittest.TestCase):
    def test_contact_elapsed_boundary_and_korea_midnight(self):
        seven_days = datetime(2026, 11, 30, 4, tzinfo=timezone.utc)
        before = seven_days - timedelta(seconds=1)
        last_success = seven_days - timedelta(days=7)
        midnight = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)
        utc_midnight = datetime(2026, 12, 1, tzinfo=timezone.utc)

        with patch("service.risk_inputs.get_settings", return_value=SimpleNamespace(cache_dir=None)):
            for label, previous, observed, last_success_at, stale in (
                ("7일 경계 전", before - timedelta(minutes=1), before, last_success, False),
                ("같은 한국 날짜의 7일 경계", before, seven_days, last_success, True),
                ("한국 날짜 자정", midnight - timedelta(seconds=1), midnight, None, True),
                ("같은 한국 날짜의 UTC 자정", utc_midnight - timedelta(seconds=1), utc_midnight, None, False),
            ):
                with self.subTest(label=label):
                    self.assert_freshness(previous, observed, [], last_success_at=last_success_at, stale=stale)

    def test_weather_snapshot_changes_when_alert_or_coverage_ends_or_source_updates(self):
        calculated_at = datetime(2026, 11, 30, 3, tzinfo=timezone.utc)
        ends_at = calculated_at + timedelta(minutes=30)
        expires_at = calculated_at + timedelta(hours=1)
        with TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            region_id = uuid4()
            source_time = (calculated_at - timedelta(minutes=10)).isoformat()
            recorded = {"fetched_at": source_time, "last_success_at": source_time, "reference_date": "2026-11-30"}
            dataset = {
                **recorded, "schema_version": 1, "dataset_version": "sample-1", "error_code": None,
                "fetch_status": "SUCCESS", "source_url": "https://example.test/weather",
            }
            area_code = "sample-area"
            areas = {
                **dataset, "source_id": "sample-areas", "coverage": {"complete": True, "region_ids": [str(region_id)]},
                "records": [{
                    "region_id": str(region_id), "area_code": area_code, "mapping_source": "시험 자료",
                    "valid_from": "2026-11-30", "valid_to": None,
                }],
            }
            alerts = {
                **dataset, "source_id": "sample-alerts", "coverage": {
                    "complete": True, "area_codes": [area_code], "alert_types": ["HEAT", "COLD"],
                    "valid_from": source_time, "valid_to": expires_at.isoformat(),
                },
                "records": [{
                    "alert_id": "sample-alert", "area_code": area_code, "type": "COLD", "level": "WARNING",
                    "source_url": dataset["source_url"], "issued_at": source_time, "is_synthetic": False,
                    "effective_at": calculated_at.isoformat(), "ended_at": ends_at.isoformat(),
                }],
            }
            (cache_dir / "weather_areas.json").write_text(json.dumps(areas), encoding="utf-8")
            alerts_file = cache_dir / "weather_alerts.json"
            alerts_file.write_text(json.dumps(alerts), encoding="utf-8")

            with patch("service.risk_inputs.get_settings", return_value=SimpleNamespace(cache_dir=cache_dir)):
                active = self.weather_source(calculated_at, region_id)
                self.assertEqual(active.value, [{"kind": "COLD", "severity": "WARNING"}])
                self.assert_freshness(calculated_at, ends_at - timedelta(seconds=1), [active.snapshot],
                                      region_id=region_id, stale=False)
                no_active_alerts = self.weather_source(ends_at, region_id)
                self.assertEqual(no_active_alerts.value, [])
                self.assert_freshness(calculated_at, ends_at, [active.snapshot], region_id=region_id, stale=True)
                self.assertIsNone(self.weather_source(expires_at, region_id))
                self.assert_freshness(ends_at, expires_at, [no_active_alerts.snapshot],
                                      region_id=region_id, stale=True)

                cache_files = {}
                observed_at = calculated_at + timedelta(minutes=1)
                self.assert_freshness(calculated_at, observed_at, [active.snapshot], region_id=region_id,
                                      stale=False, cache_files=cache_files)
                alerts_file.write_text(json.dumps(alerts | {"dataset_version": "sample-2"}), encoding="utf-8")
                self.assert_freshness(calculated_at, observed_at, [active.snapshot], region_id=region_id,
                                      stale=False, cache_files=cache_files)
                self.assertEqual(self.weather_source(observed_at, region_id).value, active.value)
                self.assert_freshness(calculated_at, observed_at, [active.snapshot], region_id=region_id, stale=True)

    def test_weather_refresh_keeps_version_and_evidence_but_not_failed_or_remapped_inputs(self):
        now = datetime(2026, 12, 13, 1, tzinfo=timezone.utc)
        later = now + timedelta(minutes=5)
        region = uuid4()
        other = uuid4()
        ttl = timedelta(minutes=10)
        with TemporaryDirectory() as directory, patch("data.risk_weather._fetch_warnings") as fetch, \
                patch("data.risk_weather.parse_warnings", return_value=[]) as parse, \
                patch("service.risk_inputs.get_settings", return_value=SimpleNamespace(cache_dir=Path(directory))):
            folder = Path(directory)
            fetch.return_value = (b"first", "", now)
            refresh_weather(folder, [region], ttl)
            first = self.weather_source(now, region).snapshot
            preserved = json.dumps(first)
            fetch.return_value = (b"second", "", later)
            refresh_weather(folder, [region], ttl)
            second = self.weather_source(later, region).snapshot
            self.assertNotEqual(first["dataset"]["source_sha256"], second["dataset"]["source_sha256"])
            self.assertEqual(first["dataset"]["dataset_version"], second["dataset"]["dataset_version"])
            self.assert_freshness(now, now + ttl, [first], region_id=region, stale=False)
            self.assertEqual(json.dumps(first), preserved)
            self.assert_freshness(now, later + ttl, [first], region_id=region, stale=True)
            refresh_weather(folder, [region, other], ttl)
            self.assert_freshness(now, later, [first], region_id=region, stale=True)
            parse.side_effect = ValueError("수집 실패")
            with self.assertRaises(ValueError):
                refresh_weather(folder, [region, other], ttl)
            self.assertIsNone(self.weather_source(later, region))

    def test_environment_refresh_keeps_only_same_version(self):
        now = datetime(2026, 12, 13, 1, tzinfo=timezone.utc)
        previous = {"field": "nearest_distance_m", "status": "KNOWN", "nearest": None,
                    "dataset": {"dataset_version": "v1", "last_success_at": "2026-12-12T10:00:00Z"}}
        row = {"as_of_at": now, "previous_as_of_at": now, "previous_external_inputs": [previous],
               "last_success_at": None}
        meta = {"dataset_version": "v1", "last_success_at": now.isoformat()}
        self.assertTrue(can_reuse_result(row, [previous | {"dataset": meta}]))
        self.assertFalse(can_reuse_result(row, [previous | {"dataset": meta | {"dataset_version": "v2"}}]))

    def assert_freshness(
        self, previous, observed, previous_sources, *, region_id=None, last_success_at=None, stale, cache_files=None,
    ):
        shared = {"latitude": None, "longitude": None, "region_id": region_id, "normalization_rules": {}}
        context = {
            **shared, "as_of_at": observed, "previous_as_of_at": previous, "last_success_at": last_success_at,
            "previous_external_inputs": previous_sources,
        }
        current_sources = [source.snapshot for source in external_sources(context, cache_files=cache_files).values()]
        self.assertEqual(can_reuse_result(context, current_sources), not stale)
        row = {**shared, "risk_stale": False, "risk_observed_at": observed, "last_success_at": last_success_at}
        snapshot = {"as_of_at": previous.isoformat(), "input_snapshot": {"external_inputs": previous_sources}}
        self.assertEqual(risk_snapshot_is_stale(row, snapshot, cache_files=cache_files), stale)

    @staticmethod
    def weather_source(as_of_at, region_id):
        return external_sources({"as_of_at": as_of_at, "latitude": None, "longitude": None, "region_id": region_id}).get(
            "weather_alerts"
        )


if __name__ == "__main__":
    unittest.main()
