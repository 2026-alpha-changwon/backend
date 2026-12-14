"""실제 수집 파서와 점수 판정에 같은 자료를 전달해 비교합니다."""

import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from data.risk_sources import load_weather_input
from data.risk_weather import refresh_weather
from service.weather_service import get_region_weather
from util.errors import ApiError


class RegionWeatherTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path = self.folder / "weather_alerts.json"
        self.when = datetime.fromisoformat("2026-12-14T10:00:00+09:00")
        self.region = uuid4()

    def collect(self, kind="한파", start="10:00"):
        columns = ("특보", "수준", "해당지역", "발표시각", "발효시각", "해제예고")
        values = (kind, "주의보", "경상남도(창원)", "2026-12-14 09:00", "2026-12-14 " + start, "내일 새벽")
        rows = ["<tr>" + "".join(f"<td>{v}</td>" for v in row) + "</tr>" for row in (columns, values)]
        html = "<table>" + "".join(rows) + "</table>"
        with patch("data.risk_weather._fetch_warnings", return_value=(html.encode(), html, self.when)):
            refresh_weather(self.folder, [self.region], timedelta(minutes=10))

    def view(self, minutes=0, code="4812351000"):
        return get_region_weather(code, self.folder, now=self.when + timedelta(minutes=minutes))

    def test_boundaries_and_risk_agree(self):
        self.collect(start="10:01")
        self.assertEqual(self.view().alert_status, "NONE")
        self.assertEqual(len(self.view().scheduled_alerts), 1)
        self.assertIsNone(self.view(1).active_alerts[0].ended_at)
        data = json.loads(self.path.read_text())
        data["records"][0]["ended_at"] = (self.when + timedelta(minutes=4)).isoformat()
        self.path.write_text(json.dumps(data))
        for minute, count in ((0, 0), (1, 1), (3, 1), (4, 0)):
            view = self.view(minute)
            risk = load_weather_input(self.folder, self.region, view.as_of_at)
            self.assertEqual(view.alert_status, "ACTIVE" if count else "NONE")
            self.assertEqual(risk.value, [{"kind": a.kind, "severity": a.severity} for a in view.active_alerts])
        self.assertEqual(self.view(4).released_alerts[0].ended_at, self.view(4).as_of_at)

    def test_none_and_expired(self):
        self.collect("강풍")
        for code in ("4812000000", "4812300000", "4812351000"):
            self.assertEqual(self.view(9, code).active_alerts, [])
        self.assertEqual(self.view(10).fetch_status, "DELAYED")
        self.assertEqual(self.view(10).alert_status, "UNKNOWN")
        self.assertIsNone(self.view(10).active_alerts)
        self.assertEqual(self.view(10).last_success_at, self.when)

    def test_failure_before_and_after_success(self):
        self.assertEqual(self.view().fetch_status, "UNAVAILABLE")
        for previous in (False, True):
            if previous:
                self.collect("폭염")
                self.assertEqual(self.view().active_alerts[0].kind, "HEAT")
            with patch("data.risk_weather._fetch_warnings", side_effect=OSError), \
                    patch("data.risk_weather.datetime") as clock, self.assertRaises(OSError):
                clock.now.return_value = self.when + timedelta(minutes=2)
                refresh_weather(self.folder, [self.region], timedelta(minutes=10))
            view = self.view(3)
            self.assertEqual((view.fetch_status, view.alert_status), ("FAILED", "UNKNOWN"))
            self.assertIsNone(view.active_alerts)
            self.assertEqual(view.last_success_at, self.when if previous else None)
            self.assertIsNone(load_weather_input(self.folder, self.region, view.as_of_at))

    def test_unknown_region_incomplete_and_synthetic(self):
        with self.assertRaises(ApiError):
            self.view(code="0000000000")
        self.path.write_text("not valid")
        self.assertEqual(self.view().fetch_status, "FAILED")
        self.collect()
        data = json.loads(self.path.read_text())
        data["records"][0]["is_synthetic"] = True
        self.path.write_text(json.dumps(data))
        self.assertEqual(self.view().alert_status, "UNKNOWN")
        data["records"] = []
        data["coverage"]["complete"] = False
        self.path.write_text(json.dumps(data))
        self.assertEqual(self.view().fetch_status, "FAILED")
