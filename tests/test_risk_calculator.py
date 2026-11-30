"""운영 기본값과 분리한 시험 모델로 위험점수 계산을 검증합니다."""

import json
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from service.risk_calculator import RiskConfigurationError, RiskInput, calculate_risk


AS_OF_AT = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)
WEIGHTS = dict(zip(
    ("INCOME", "AGE_HOUSEHOLD", "HEALTH_FALL", "ENVIRONMENT", "WEATHER", "CONTACT_GAP"),
    map(Decimal, ("0.25", "0.20", "0.20", "0.15", "0.10", "0.10")),
))
GRADE_BOUNDARIES = [
    {"code": "LOW", "lower": 0, "upper": 40, "include_lower": True, "include_upper": False},
    {"code": "MEDIUM", "lower": 40, "upper": 70, "include_lower": True, "include_upper": False},
    {"code": "HIGH", "lower": 70, "upper": 100, "include_lower": True, "include_upper": True},
]


def rule(method, **parameters):
    return {"method": method, "parameters": parameters, "missing_policy": "INCOMPLETE"}


def bands(bounds, scores, bound_key="min"):
    return [{bound_key: bound, "score": score} for bound, score in zip(bounds, scores)]


RULES = {
    "INCOME": rule("CATEGORY_MAP", scores={"GENERAL": 0, "LOW_INCOME": 100}),
    "AGE_HOUSEHOLD": rule(
        "AGE_PLUS_HOUSEHOLD",
        age_bands=bands([0, 65, 75, 85], [0, 20, 40, 60]),
        household_scores={"WITH_FAMILY": 0, "ELDERLY_COUPLE": 20, "SINGLE": 40},
    ),
    "HEALTH_FALL": rule(
        "HEALTH_FALL_SUM",
        fall_scores={"false": 0, "true": 40},
        mobility_scores={"INDEPENDENT": 0, "WALKING_AID": 20, "NEEDS_ASSISTANCE": 40},
        health_flag_scores={"empty": 0, "present": 20},
    ),
    "ENVIRONMENT": rule("DISTANCE_BANDS", bands=bands([200, 500], [100, 50], "max_m"), otherwise_score=0),
    "WEATHER": rule(
        "MAX_ALERT_PLUS_VULNERABILITY",
        severity_scores={"ADVISORY": 60, "WARNING": 80},
        vulnerability_scores={"false": 0, "true": 20},
        none_score=0,
    ),
    "CONTACT_GAP": rule("ELAPSED_DAY_BANDS", bands=bands([0, 7, 14, 21, 28], [0, 25, 50, 75, 100]), no_success_score=100),
}


def known(value):
    return RiskInput(value, "KNOWN", "시험 자료")


class RiskCalculatorTests(unittest.TestCase):
    def setUp(self):
        self.inputs = {
            "income_band": known("LOW_INCOME"),
            "birth_date": known(date(1946, 12, 1)),
            "household_type": known("SINGLE"),
            "fall_history": known(True),
            "mobility": known("WALKING_AID"),
            "health_flags": known(["HYPERTENSION"]),
            "nearest_distance_m": known(Decimal("350")),
            "weather_alerts": known([{"kind": "HEAT", "severity": "ADVISORY"}]),
            "cooling_vulnerable": known(True),
            "last_success_at": known(AS_OF_AT - timedelta(days=8)),
        }

    def calculate(self, *, at=AS_OF_AT, weights=WEIGHTS, rules=RULES, grade_boundaries=GRADE_BOUNDARIES):
        return calculate_risk(at, self.inputs, weights, rules, grade_boundaries)

    def test_calculates_six_configured_contributions_and_exposes_raw_evidence(self):
        self.inputs["nearest_distance_m"] = replace(
            self.inputs["nearest_distance_m"], source_label="시험 외부 자료", reference_at=AS_OF_AT,
            evidence_text="가장 가까운 지점은 350m입니다.",
        )

        result = self.calculate()

        self.assertEqual((result.completeness, result.score, result.grade), ("COMPLETE", Decimal(75), "HIGH"))
        self.assertEqual([factor.normalized_value for factor in result.factors], [100, 80, 80, 50, 80, 25])
        self.assertEqual([factor.contribution for factor in result.factors], [25, 16, 16, Decimal("7.5"), 8, Decimal("2.5")])
        environment = result.factors[3]
        self.assertEqual(environment.source_label, "시험 외부 자료")
        self.assertEqual(environment.reference_at, AS_OF_AT)
        self.assertIn("350m", environment.evidence_text)
        self.assertEqual(json.loads(json.dumps(environment.raw_input))["values"], {"nearest_distance_m": "350"})

    def test_confirmed_false_empty_and_absence_are_distinct_from_missing(self):
        self.inputs.update(
            fall_history=known(False), mobility=known("INDEPENDENT"), health_flags=known([]),
            nearest_distance_m=known(None), weather_alerts=known([]), last_success_at=known(None),
        )
        del self.inputs["cooling_vulnerable"]
        result = self.calculate()
        self.assertEqual(result.completeness, "COMPLETE")
        self.assertEqual([factor.normalized_value for factor in result.factors[2:]], [0, 0, 0, 100])

        self.inputs["nearest_distance_m"] = RiskInput(None, "UNAVAILABLE", "외부 자료", missing_reason="수집 실패")
        self.inputs["fall_history"] = RiskInput(None, "UNCONFIRMED", "시험 자료", missing_reason="미확인")
        result = self.calculate()
        self.assertEqual((result.completeness, result.score, result.grade), ("INCOMPLETE", None, None))
        self.assertEqual(result.factors[2].input_status, "UNCONFIRMED")
        self.assertEqual(result.factors[3].input_status, "UNAVAILABLE")
        self.assertIn("수집 실패", result.factors[3].missing_reason)
        self.assertIsNone(result.factors[3].contribution)
        self.assertEqual(result.factors[4].contribution, Decimal(0))

    def test_multiple_alerts_use_largest_value_and_require_only_related_inputs(self):
        self.inputs["weather_alerts"] = known([
            {"kind": "HEAT", "severity": "ADVISORY"},
            {"kind": "COLD", "severity": "WARNING"},
        ])
        self.inputs["cooling_vulnerable"] = known(False)
        weather = self.calculate().factors[4]
        self.assertEqual(weather.input_status, "MISSING")
        self.assertEqual(weather.raw_input["values"]["cooling_vulnerable"], False)
        self.assertIsNone(weather.normalized_value)

        self.inputs["heating_vulnerable"] = known(True)
        self.assertEqual(self.calculate().factors[4].normalized_value, Decimal(100))

    def test_age_date_distance_and_elapsed_boundaries(self):
        self.inputs["birth_date"] = known(date(1951, 12, 1))
        self.assertEqual(self.calculate().factors[1].normalized_value, Decimal(80))
        self.assertEqual(self.calculate(at=AS_OF_AT - timedelta(seconds=1)).factors[1].normalized_value, Decimal(60))
        for distance, expected in ((200, 100), ("200.00001", 50), (500, 50), ("500.00001", 0)):
            with self.subTest(distance=distance):
                self.inputs["nearest_distance_m"] = known(distance)
                self.assertEqual(self.calculate().factors[3].normalized_value, Decimal(expected))
        self.inputs["last_success_at"] = known(AS_OF_AT - timedelta(days=7) + timedelta(microseconds=1))
        self.assertEqual(self.calculate().factors[5].normalized_value, Decimal(0))
        self.inputs["last_success_at"] = known(AS_OF_AT - timedelta(days=7))
        self.assertEqual(self.calculate().factors[5].normalized_value, Decimal(25))

    def test_grades_use_unrounded_decimal_score(self):
        weights = {code: Decimal(int(code == "INCOME")) for code in WEIGHTS}
        for score, grade in (("69.999999", "MEDIUM"), ("70", "HIGH")):
            with self.subTest(score=score):
                rules = RULES | {"INCOME": rule("CATEGORY_MAP", scores={"GENERAL": 0, "LOW_INCOME": score})}
                result = self.calculate(weights=weights, rules=rules)
                self.assertEqual(result.score, Decimal(score))
                self.assertEqual(result.grade, grade)

    def test_rejects_inconsistent_model_configuration(self):
        with self.assertRaises(RiskConfigurationError):
            self.calculate(weights=WEIGHTS | {"INCOME": Decimal("0.26")})
        with self.assertRaises(RiskConfigurationError):
            self.calculate(rules={})
        with self.assertRaises(RiskConfigurationError):
            self.calculate(grade_boundaries=[GRADE_BOUNDARIES[0] | {"include_upper": True}, *GRADE_BOUNDARIES[1:]])


if __name__ == "__main__":
    unittest.main()
