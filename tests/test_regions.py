"""R10 고정 통계와 시범 배정, 법정동 매핑 검증입니다."""

from datetime import datetime
from unittest.mock import MagicMock, patch
from uuid import uuid4

from config.database import get_connection
from data.public_data import snapshot
from main import app
from tests.test_clients import APIRequestCase


class RegionTests(APIRequestCase):
    def setUp(self):
        super().setUp()
        self.connection = MagicMock()
        app.dependency_overrides[get_connection] = lambda: self.connection
        self.pilot, self.ambiguous = uuid4(), uuid4()
        result = self.connection.execute.return_value
        result.fetchone.return_value = {"queried_at": datetime.fromisoformat("2026-12-13T02:00:00+09:00")}
        result.fetchall.return_value = [
            {"code_system": "MOIS_ADMIN_DONG", "code": "4812351000", "region_id": self.pilot},
            {"code_system": "MOIS_LEGAL_DONG", "code": "4812710400", "region_id": self.ambiguous},
        ]
        clients = [{"region_id": k, "risk_snapshot": None, "calculation_status": "PENDING"}
                   for k in (self.pilot, self.pilot, self.ambiguous)]
        rows = patch("service.region_service.assignment_rows", return_value=clients)
        rows.start()
        self.addCleanup(rows.stop)

    def test_hierarchy_and_multiple_dongs(self):
        data = self.get_data("/regions")
        self.assertEqual(len(data["items"]), 61)
        self.assertEqual(len(data["mappings"]), 355)
        self.assertEqual(len({x["legal_code"] for x in data["mappings"] if x["multiple_dongs"]}), 30)
        items = self.get_data("/regions", {"pilot_only": True, "parent_code": "4812300000"})["items"]
        self.assertEqual([x["name"] for x in items], ["반송동", "중앙동", "사파동"])
        self.assertEqual(items[0]["region_id"], str(self.pilot))
        mapped = self.get_data("/regions", {"legal_code": "4812311900"})
        self.assertEqual({x["name"] for x in mapped["items"]}, {"반송동", "용지동"})
        self.assertTrue(all(x["multiple_dongs"] for x in mapped["mappings"]))
        for code in ("4812751000", "4812754500"):
            data = self.get_data(f"/regions/{code}/indicators")
            self.assertIsNone(data["region"]["region_id"])
            self.assertEqual(data["assignment"]["ambiguous_count"], 1)
            self.assertEqual(data["assignment"]["assigned_count"], 0)
        self.assertEqual(self.get_data("/regions/4812700000/indicators")["assignment"]["assigned_count"], 1)

    def test_fixed_public_data_independent_of_assignment(self):
        data = self.get_data("/regions/4812351000/indicators")
        metrics = {item["metric"]: item for item in data["public_indicators"]}
        self.assertEqual(data["assignment"]["assigned_count"], 2)
        self.assertEqual(data["assignment"]["unknown_risk_count"], 2)
        self.assertEqual(metrics["age65_percent"]["numerator"], 6673)
        self.assertEqual(metrics["age65_percent"]["denominator"], 37429)
        self.assertEqual(metrics["age65_percent"]["ranked_regions"], 55)
        self.assertEqual(metrics["age65_single_percent"]["denominator"], 4256)
        self.assertEqual(metrics["age65_single_percent"]["numerator"], 1372)
        self.assertEqual(metrics["basic_pension_recipients"]["value"], 2986)
        self.assertEqual(metrics["basic_pension_recipients"]["source"]["reference_date"], "2025-09-01")
        for key in ("elderly_living_alone", "basic_livelihood_recipients", "protection_zones"):
            self.assertIsNone(metrics[key]["value"])
            self.assertTrue(metrics[key]["missing_reason"])
        district = self.get_data("/regions/4812300000/indicators")
        values = {item["metric"]: item["value"] for item in district["public_indicators"]}
        self.assertEqual(values["protection_zones"], 1)
        self.assertEqual(values["basic_livelihood_recipients"], 3431)
        self.assertEqual(values["senior_centers"], 117)
        self.assertIsNone(values["basic_pension_recipients"])

    def test_region_validation(self):
        self.assert_error("/regions", 422, "INVALID_REQUEST", {"worker_id": str(uuid4())})
        self.assert_error("/regions/9999999999/indicators", 404, "REGION_NOT_FOUND")
        self.assert_error("/regions/4812351000/indicators", 404, "REFERENCE_MONTH_UNAVAILABLE",
                          {"reference_month": "2026-10"})

    def test_populations_reconcile(self):
        population = snapshot("population")["regions"]
        for name, fields in (("population", ["population_total", "age65_plus"]),
                             ("households", ["single_households", "age65_single_households"])):
            rows = snapshot(name)["regions"]
            self.assertEqual({x["code"] for x in rows}, {x["code"] for x in population})
            for row in rows:
                if row["level"] != "EUP_MYEON_DONG":
                    children = [r for r in rows if r["parent_code"] == row["code"]]
                    for key in fields:
                        self.assertEqual(row[key], sum(r[key] for r in children))
